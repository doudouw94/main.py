import os
import time as _time
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import discord
import psycopg2
from psycopg2.pool import SimpleConnectionPool
from discord import app_commands
from discord.ext import commands, tasks

TZ = ZoneInfo("Europe/Paris")

# ==================== CONFIG ====================
WARN_CHANNEL_ID = 1522688884368998550   # salon où les commandes de warn sont autorisées (None = partout)
OPERATION_HOUR = 21
OPERATION_MINUTE = 0
ROLE_NAME = "vendetta"      # utilisé seulement tant qu'aucun rôle n'est choisi avec p!setrole
NOM_SERVEUR = "La Parca"
WARN_MAX = 3                # au 3e warn -> "c'est terminé"
WARN_EXPIRATION_JOURS = 7   # chaque warn disparaît tout seul après 7 jours
LOCK_ID = 828282            # différent de celui du bot quota (ne pas mettre 727272)

EFFACE_APRES = 5            # secondes avant que les petits messages privés s'effacent tout seuls
FERME_APRES = 180           # secondes avant que les fenêtres Valider / Corriger / Semaine se ferment toutes seules

HEURE_OP = f"{OPERATION_HOUR}h{OPERATION_MINUTE:02d}"
STATUTS = {
    "present": ("✅", "Présent"),
    "late": ("⏰", "En retard"),
    "absent": ("❌", "Absent"),
}
# Tableau récolte / labo : clé -> (nom affiché, emoji). Tu peux ajouter une activité ici (5 maximum).
ACTIVITES = {
    "recolte": ("Récolte", "🌿"),
    "labo": ("Laboratoire", "🧪"),
}


# ==================== BOT ====================
class PresenceBot(commands.Bot):
    async def setup_hook(self):
        # Boutons permanents : ils marchent encore après un redémarrage Railway
        self.add_view(PresenceView())
        self.add_view(ActivitesView())
        self.add_view(PanneauView())
        # Clic droit sur un joueur > Applications > Warn / Voir les warns
        self.tree.add_command(menu_warn)
        self.tree.add_command(menu_voir_warns)


intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = PresenceBot(command_prefix="p!", intents=intents)


# ==================== DATABASE ====================
_pool = None


def get_pool():
    global _pool
    if _pool is None:
        _pool = SimpleConnectionPool(
            1, 5, os.getenv("DATABASE_URL"),
            keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3,
        )
    return _pool


@contextmanager
def db():
    """Donne un curseur, commit, puis rend la connexion au pool (l'ancien code ne fermait jamais ses connexions)."""
    pool = get_pool()
    conn = pool.getconn()
    if conn.closed:
        pool.putconn(conn, close=True)
        conn = pool.getconn()
    broken = False
    try:
        with conn.cursor() as c:
            yield c
        conn.commit()
    except (psycopg2.OperationalError, psycopg2.InterfaceError):
        broken = True
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn, close=broken or bool(conn.closed))


def migrate_database():
    with db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS presences (
                id SERIAL PRIMARY KEY,
                operation_date DATE NOT NULL,
                user_id BIGINT NOT NULL,
                username TEXT,
                status TEXT NOT NULL,
                note TEXT,
                submitted_at TIMESTAMP DEFAULT NOW(),
                UNIQUE(operation_date, user_id)
            )""")
        c.execute("""
            CREATE TABLE IF NOT EXISTS presence_messages (
                operation_date DATE PRIMARY KEY,
                channel_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL
            )""")
        c.execute("CREATE INDEX IF NOT EXISTS presence_messages_msg ON presence_messages (message_id)")
        # Tables propres à ce bot (noms différents du bot quota pour ne pas se marcher dessus
        # si les deux bots utilisent la même base)
        c.execute("""
            CREATE TABLE IF NOT EXISTS presence_members (
                user_id BIGINT PRIMARY KEY,
                username TEXT
            )""")
        c.execute("""
            CREATE TABLE IF NOT EXISTS presence_config (
                key TEXT PRIMARY KEY,
                value TEXT
            )""")
        c.execute("""
            CREATE TABLE IF NOT EXISTS warns (
                id SERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                guild_id BIGINT NOT NULL,
                moderator_id BIGINT NOT NULL,
                reason TEXT NOT NULL,
                warned_at TIMESTAMP DEFAULT NOW()
            )""")
        c.execute("""
            CREATE TABLE IF NOT EXISTS activite_presences (
                day DATE NOT NULL,
                user_id BIGINT NOT NULL,
                activite TEXT NOT NULL,
                pointe_par BIGINT,
                pointe_a TIMESTAMPTZ NOT NULL,
                PRIMARY KEY (day, user_id, activite)
            )""")
        # valide_par vide = en attente de validation
        c.execute("ALTER TABLE activite_presences ADD COLUMN IF NOT EXISTS valide_par BIGINT")
        c.execute("""
            CREATE TABLE IF NOT EXISTS activite_messages (
                day DATE PRIMARY KEY,
                channel_id BIGINT NOT NULL,
                message_id BIGINT NOT NULL
            )""")
    print("✅ Base de données prête !")


def get_config(key):
    with db() as c:
        c.execute("SELECT value FROM presence_config WHERE key = %s", (key,))
        row = c.fetchone()
    return row[0] if row else None


def set_config(key, value):
    with db() as c:
        c.execute("""INSERT INTO presence_config (key, value) VALUES (%s, %s)
                     ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""", (key, str(value)))


def today():
    """Date du jour à l'heure de Paris (Railway tourne en heure UTC)."""
    return datetime.now(TZ).date()


def get_members():
    with db() as c:
        c.execute("SELECT user_id, username FROM presence_members ORDER BY LOWER(username)")
        return c.fetchall()


# ==================== OUTILS ====================
def nom_propre(name):
    """Enlève les polices fantaisie et les caractères invisibles."""
    t = unicodedata.normalize("NFKC", name or "")
    return "".join(ch for ch in t if unicodedata.category(ch) not in ("Cf", "Mn")).strip()


def norm(text):
    return nom_propre(text).casefold()


def ids_config(key):
    raw = get_config(key)
    return {int(x) for x in raw.split(",") if x.strip()} if raw else set()


def find_roles(guild):
    """Rôle suivi : celui choisi avec p!setrole, sinon les rôles dont le nom contient ROLE_NAME."""
    ids = ids_config("role_ids")
    if ids:
        return [r for r in (guild.get_role(i) for i in ids) if r]
    return [r for r in guild.roles if norm(ROLE_NAME) in norm(r.name)]


def is_grade(member):
    """Gradé = admin, ou peut expulser des membres, ou a un rôle choisi avec p!setgrade."""
    if not isinstance(member, discord.Member):
        return False
    perms = member.guild_permissions
    if perms.administrator or perms.kick_members:
        return True
    ids = ids_config("grade_role_ids")
    return any(r.id in ids for r in member.roles)


def grade_only():
    async def predicate(ctx):
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        if is_grade(ctx.author):
            return True
        raise commands.CheckFailure("grade")
    return commands.check(predicate)


def in_warn_channel():
    async def predicate(ctx):
        if WARN_CHANNEL_ID is None or ctx.channel.id == WARN_CHANNEL_ID:
            return True
        await ctx.send(f"❌ Les warns se gèrent dans <#{WARN_CHANNEL_ID}>.")
        return False
    return commands.check(predicate)


def champs(embed, titre, lignes):
    """Ajoute une liste dans l'embed en la coupant en plusieurs champs (limite Discord : 1024 caractères)."""
    bloc, n = "", 0
    for ligne in lignes:
        if len(bloc) + len(ligne) + 1 > 1024:
            embed.add_field(name=titre if n == 0 else f"{titre} (suite)", value=bloc, inline=False)
            bloc, n = "", n + 1
        bloc += ligne + "\n"
    if bloc:
        embed.add_field(name=titre if n == 0 else f"{titre} (suite)", value=bloc, inline=False)


# ==================== SYNC DU RÔLE ====================
async def sync_members():
    changed = False
    gid = get_config("guild_id")
    for guild in bot.guilds:
        if gid and guild.id != int(gid):
            continue
        roles = find_roles(guild)
        if not roles:
            # Important : on ne vide PAS la liste si le rôle est introuvable (ex : rôle renommé)
            print(f"⚠️ Rôle suivi introuvable dans {guild.name} : tape p!setrole sur Discord")
            continue
        if not guild.chunked:
            await guild.chunk()

        members = {m.id: m.display_name for role in roles for m in role.members if not m.bot}
        with db() as c:
            c.execute("SELECT user_id, username FROM presence_members")
            existing = dict(c.fetchall())
            for uid, name in members.items():
                if uid not in existing:
                    c.execute("INSERT INTO presence_members (user_id, username) VALUES (%s, %s)", (uid, name))
                    changed = True
                elif existing[uid] != name:
                    c.execute("UPDATE presence_members SET username = %s WHERE user_id = %s", (name, uid))
                    changed = True
            for uid in existing:
                if uid not in members:
                    c.execute("DELETE FROM presence_members WHERE user_id = %s", (uid,))
                    changed = True
    if changed:
        await refresh_tableau(today())
        await refresh_activites(today())


@bot.event
async def on_member_update(before: discord.Member, after: discord.Member):
    if before.roles == after.roles and before.display_name == after.display_name:
        return
    suivis = {r.id for r in find_roles(after.guild)}
    avant = any(r.id in suivis for r in before.roles)
    apres = any(r.id in suivis for r in after.roles)
    if avant != apres or (apres and before.display_name != after.display_name):
        await sync_members()


@bot.event
async def on_member_remove(member: discord.Member):
    if member.id in {uid for uid, _n in get_members()}:
        await sync_members()


# ==================== TABLEAU DE PRÉSENCE ====================
def build_embed(day):
    users = get_members()
    with db() as c:
        c.execute("SELECT user_id, status, note FROM presences WHERE operation_date = %s", (day,))
        data = {uid: (status, note) for uid, status, note in c.fetchall()}

    embed = discord.Embed(
        title=f"📋 Présences - Opération {HEURE_OP} - {day:%d/%m/%Y}",
        description=f"Opération de ce soir à **{HEURE_OP}**.\nClique sur un bouton pour donner ta présence.",
        color=discord.Color.blurple(),
    )
    if not users:
        embed.description += "\n\n⚠️ Aucun membre suivi : un admin doit taper `p!setrole`."
        return embed

    listes = {"present": [], "late": [], "absent": [], None: []}
    for uid, name in users:
        nom = discord.utils.escape_markdown(nom_propre(name) or str(uid))
        status, note = data.get(uid, (None, None))
        if status == "late":
            listes["late"].append(f"⏰ {nom}" + (f" ({note})" if note else ""))
        elif status in ("present", "absent"):
            listes[status].append(f"{STATUTS[status][0]} {nom}")
        else:
            listes[None].append(f"⚪ {nom}")

    for key, titre in (("present", "✅ Présents"), ("late", "⏰ En retard"),
                       ("absent", "❌ Absents"), (None, "⚪ Pas encore répondu")):
        if listes[key]:
            champs(embed, f"{titre} ({len(listes[key])})", listes[key])

    embed.set_footer(text=f"✅ {len(listes['present'])} · ⏰ {len(listes['late'])} · ❌ {len(listes['absent'])} · "
                          f"⚪ {len(listes[None])} • MAJ {datetime.now(TZ):%H:%M}")
    return embed


def get_table(day):
    with db() as c:
        c.execute("SELECT channel_id, message_id FROM presence_messages WHERE operation_date = %s", (day,))
        return c.fetchone()


def get_table_day(message_id):
    with db() as c:
        c.execute("SELECT operation_date FROM presence_messages WHERE message_id = %s", (message_id,))
        row = c.fetchone()
    return row[0] if row else None


async def refresh_tableau(day):
    row = get_table(day)
    if not row:
        return
    channel = bot.get_channel(row[0])
    if not channel:
        return
    try:
        # Les boutons ne restent que sur le tableau du jour
        view = PresenceView() if day == today() else None
        await channel.get_partial_message(row[1]).edit(embed=build_embed(day), view=view)
    except discord.NotFound:
        print(f"⚠️ Tableau du {day} introuvable (supprimé ?)")
    except Exception as e:
        print(f"Erreur refresh tableau: {e!r}")


async def create_daily_presence_table(force=False):
    """Crée le tableau du jour s'il n'existe pas (force=True : le recrée)."""
    ch_id = get_config("tableau_channel")
    if not ch_id:
        return
    channel = bot.get_channel(int(ch_id))
    if not channel:
        return
    day = today()

    existant = get_table(day)
    if existant and not force:
        return
    if existant:
        try:
            old = bot.get_channel(existant[0])
            if old:
                await old.get_partial_message(existant[1]).delete()
        except discord.HTTPException:
            pass

    # Retire les boutons du tableau d'hier (sinon des gens cliquent dessus par erreur)
    with db() as c:
        c.execute("""SELECT operation_date FROM presence_messages WHERE operation_date < %s
                     ORDER BY operation_date DESC LIMIT 1""", (day,))
        prev = c.fetchone()
    if prev:
        await refresh_tableau(prev[0])

    msg = await channel.send(embed=build_embed(day), view=PresenceView())
    with db() as c:
        c.execute("""INSERT INTO presence_messages (operation_date, channel_id, message_id) VALUES (%s, %s, %s)
                     ON CONFLICT (operation_date) DO UPDATE
                     SET channel_id = EXCLUDED.channel_id, message_id = EXCLUDED.message_id""",
                  (day, channel.id, msg.id))
    print(f"✅ Tableau de présence créé pour le {day}")


# ==================== BOUTONS DE PRÉSENCE ====================
async def verifier(interaction: discord.Interaction):
    """Vérifie que le clic est valable. Retourne le jour du tableau, ou None (et répond à l'utilisateur)."""
    day = get_table_day(interaction.message.id)
    if day != today():
        await interaction.response.send_message("❌ Ce tableau est terminé, utilise celui d'aujourd'hui.",
                                                ephemeral=True, delete_after=EFFACE_APRES)
        return None
    if interaction.user.id not in {uid for uid, _n in get_members()}:
        await interaction.response.send_message("❌ Tu ne fais pas partie des membres suivis.", ephemeral=True, delete_after=EFFACE_APRES)
        return None
    return day


async def enregistrer(interaction: discord.Interaction, day, status, note=None):
    with db() as c:
        c.execute("""
            INSERT INTO presences (operation_date, user_id, username, status, note)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (operation_date, user_id)
            DO UPDATE SET status = EXCLUDED.status, note = EXCLUDED.note,
                          username = EXCLUDED.username, submitted_at = NOW()
        """, (day, interaction.user.id, interaction.user.display_name, status, note))
    # Pas de message à rejeter : le tableau se met à jour directement, c'est la confirmation
    await interaction.response.edit_message(embed=build_embed(day), view=PresenceView())


class RetardModal(discord.ui.Modal, title="⏰ En retard"):
    minutes = discord.ui.TextInput(label="Combien de minutes de retard ?", placeholder="ex : 15", max_length=3)

    def __init__(self, day):
        super().__init__()
        self.day = day

    async def on_submit(self, interaction: discord.Interaction):
        txt = self.minutes.value.strip()
        if not txt.isdigit():
            return await interaction.response.send_message("❌ Mets juste un nombre (ex : 15).", ephemeral=True, delete_after=EFFACE_APRES)
        if self.day != today():
            return await interaction.response.send_message("❌ Ce tableau est terminé.", ephemeral=True, delete_after=EFFACE_APRES)
        await enregistrer(interaction, self.day, "late", f"{int(txt)} min")


class PresenceView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Présent", emoji="✅", style=discord.ButtonStyle.success, custom_id="presence:present")
    async def present(self, interaction: discord.Interaction, button: discord.ui.Button):
        day = await verifier(interaction)
        if day:
            await enregistrer(interaction, day, "present")

    @discord.ui.button(label="En retard", emoji="⏰", style=discord.ButtonStyle.secondary, custom_id="presence:late")
    async def late(self, interaction: discord.Interaction, button: discord.ui.Button):
        day = await verifier(interaction)
        if day:
            # Petite fenêtre pour taper les minutes (au lieu d'écrire dans le salon)
            await interaction.response.send_modal(RetardModal(day))

    @discord.ui.button(label="Absent", emoji="❌", style=discord.ButtonStyle.danger, custom_id="presence:absent")
    async def absent(self, interaction: discord.Interaction, button: discord.ui.Button):
        day = await verifier(interaction)
        if day:
            await enregistrer(interaction, day, "absent")


# ==================== RÉCOLTE / LABORATOIRE ====================
# Un tableau par jour : le joueur clique sur l'activité où il est présent (⏳), puis un valideur confirme (✅).
# Les valideurs (rôles ou personnes) se choisissent avec p!setvalideurs.

def is_valideur(member):
    """Valideur = admin, ou choisi avec p!setvalideurs (directement ou par un de ses rôles)."""
    if not isinstance(member, discord.Member):
        return False
    if member.guild_permissions.administrator or member.id in ids_config("valideur_user_ids"):
        return True
    ids = ids_config("valideur_role_ids")
    return any(r.id in ids for r in member.roles)


def get_activites(day):
    """(membre, activité) -> (heure de pointage, validé ?), pour un jour."""
    with db() as c:
        c.execute("SELECT user_id, activite, pointe_a, valide_par FROM activite_presences WHERE day = %s", (day,))
        return {(uid, act): (quand, par is not None) for uid, act, quand, par in c.fetchall()}


def declarer_activite(day, user_id, activite):
    """Clic d'un joueur. Retourne "ajoute", "enleve" (encore en attente) ou "valide" (déjà validée)."""
    with db() as c:
        c.execute("""DELETE FROM activite_presences
                     WHERE day = %s AND user_id = %s AND activite = %s AND valide_par IS NULL""",
                  (day, user_id, activite))
        if c.rowcount:
            return "enleve"
        c.execute("""INSERT INTO activite_presences (day, user_id, activite, pointe_par, pointe_a)
                     VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                  (day, user_id, activite, user_id, datetime.now(TZ)))
        return "ajoute" if c.rowcount else "valide"


def corriger_activite(day, user_id, activite, par):
    """Correction par un valideur : validée -> enlevée ; absente ou en attente -> validée."""
    with db() as c:
        c.execute("""DELETE FROM activite_presences
                     WHERE day = %s AND user_id = %s AND activite = %s AND valide_par IS NOT NULL""",
                  (day, user_id, activite))
        if c.rowcount:
            return
        c.execute("""INSERT INTO activite_presences (day, user_id, activite, pointe_par, pointe_a, valide_par)
                     VALUES (%s, %s, %s, %s, %s, %s)
                     ON CONFLICT (day, user_id, activite) DO UPDATE SET valide_par = EXCLUDED.valide_par""",
                  (day, user_id, activite, par, datetime.now(TZ), par))


def get_attente():
    """Présences à valider des 7 derniers jours (celles d'avant minuit restent donc validables)."""
    with db() as c:
        c.execute("""SELECT day, user_id, activite, pointe_a FROM activite_presences
                     WHERE valide_par IS NULL AND day >= %s ORDER BY day, pointe_a""",
                  (today() - timedelta(days=7),))
        return c.fetchall()


def trancher_activite(day, user_id, activite, ok, par):
    """Valide ou refuse une présence en attente. Retourne False si quelqu'un l'a déjà traitée."""
    with db() as c:
        if ok:
            c.execute("""UPDATE activite_presences SET valide_par = %s
                         WHERE day = %s AND user_id = %s AND activite = %s AND valide_par IS NULL""",
                      (par, day, user_id, activite))
        else:
            c.execute("""DELETE FROM activite_presences
                         WHERE day = %s AND user_id = %s AND activite = %s AND valide_par IS NULL""",
                      (day, user_id, activite))
        return c.rowcount > 0


def get_activite_table(day):
    with db() as c:
        c.execute("SELECT channel_id, message_id FROM activite_messages WHERE day = %s", (day,))
        return c.fetchone()


def build_activites_embed(day):
    users = get_members()
    data = get_activites(day)
    embed = discord.Embed(
        title=f"🌿🧪 Récolte & Laboratoire - {day:%d/%m/%Y}",
        description=("Clique sur l'activité où tu es présent. Re-clique pour t'enlever.\n"
                     "⏳ en attente de validation · ✅ validé"),
        color=discord.Color.green(),
    )
    if not users:
        embed.description += "\n\n⚠️ Aucun membre suivi : un admin doit taper `p!setrole`."
        return embed

    noms = {uid: discord.utils.escape_markdown(nom_propre(name) or str(uid)) for uid, name in users}
    compteurs = []
    for act, (label, emoji) in ACTIVITES.items():
        presents = sorted((*data[(uid, act)], noms[uid]) for uid in noms if (uid, act) in data)
        lignes = [f"{'✅' if ok else '⏳'} {nom} ({quand.astimezone(TZ):%H:%M})" for quand, ok, nom in presents]
        valides = sum(ok for _q, ok, _n in presents)
        attente = len(presents) - valides
        titre = f"{emoji} {label} : {valides} validé(s)" + (f", {attente} en attente" if attente else "")
        champs(embed, titre, lignes or ["*Personne pour l'instant*"])
        compteurs.append(f"{emoji} {valides}/{len(users)}")

    rien = [f"⚪ {noms[uid]}" for uid in noms if not any((uid, act) in data for act in ACTIVITES)]
    if rien:
        champs(embed, f"⚪ Aucune activité aujourd'hui ({len(rien)})", rien)
    embed.set_footer(text=f"{' · '.join(compteurs)} • MAJ {datetime.now(TZ):%H:%M}")
    return embed


def build_semaine_embed(semaines=0):
    """Total par membre, du lundi au dimanche (semaines=1 : la semaine dernière)."""
    t = today()
    debut = t - timedelta(days=t.weekday()) - timedelta(weeks=semaines)
    fin = debut + timedelta(days=6)
    with db() as c:
        c.execute("""SELECT user_id, activite, COUNT(*) FROM activite_presences
                     WHERE day BETWEEN %s AND %s AND valide_par IS NOT NULL
                     GROUP BY user_id, activite""", (debut, fin))
        totaux = {(uid, act): n for uid, act, n in c.fetchall()}

    classement = []
    for uid, name in get_members():
        nombres = [totaux.get((uid, act), 0) for act in ACTIVITES]
        detail = " · ".join(f"{emoji} {n}" for n, (_l, emoji) in zip(nombres, ACTIVITES.values()))
        nom = discord.utils.escape_markdown(nom_propre(name) or str(uid))
        classement.append((-sum(nombres), nom.casefold(), f"**{nom}** : {detail}"))
    classement.sort()
    embed = discord.Embed(title=f"📅 Récolte & Laboratoire - du {debut:%d/%m} au {fin:%d/%m}",
                          description="\n".join(ligne for _t, _n, ligne in classement)[:4000] or "Aucun membre suivi.",
                          color=discord.Color.gold())
    embed.set_footer(text="Nombre de jours de présence validés")
    return embed


async def refresh_activites(day):
    row = get_activite_table(day)
    if not row:
        return
    channel = bot.get_channel(row[0])
    if not channel:
        return
    try:
        view = ActivitesView() if day == today() else None
        await channel.get_partial_message(row[1]).edit(embed=build_activites_embed(day), view=view)
    except discord.NotFound:
        print(f"⚠️ Tableau récolte/labo du {day} introuvable (supprimé ?)")
    except Exception as e:
        print(f"Erreur refresh récolte/labo: {e!r}")


async def create_daily_activites_table(force=False):
    """Crée le tableau récolte/labo du jour s'il n'existe pas (force=True : le recrée)."""
    ch_id = get_config("activites_channel")
    channel = bot.get_channel(int(ch_id)) if ch_id else None
    if not channel:
        return
    day = today()
    existant = get_activite_table(day)
    if existant and not force:
        return
    if existant:
        try:
            old = bot.get_channel(existant[0])
            if old:
                await old.get_partial_message(existant[1]).delete()
        except discord.HTTPException:
            pass

    # Retire les boutons du tableau précédent
    with db() as c:
        c.execute("SELECT day FROM activite_messages WHERE day < %s ORDER BY day DESC LIMIT 1", (day,))
        prev = c.fetchone()
    if prev:
        await refresh_activites(prev[0])

    msg = await channel.send(embed=build_activites_embed(day), view=ActivitesView())
    with db() as c:
        c.execute("""INSERT INTO activite_messages (day, channel_id, message_id) VALUES (%s, %s, %s)
                     ON CONFLICT (day) DO UPDATE
                     SET channel_id = EXCLUDED.channel_id, message_id = EXCLUDED.message_id""",
                  (day, channel.id, msg.id))
    print(f"✅ Tableau récolte/labo créé pour le {day}")


class CorrigerMembreView(discord.ui.View):
    """Valideurs : ajoute ou enlève la présence d'un membre (vert = validé)."""

    def __init__(self, day, uid, nom):
        super().__init__(timeout=180)
        self.day, self.uid, self.nom = day, uid, nom
        self.rebuild()

    def rebuild(self):
        self.clear_items()
        data = get_activites(self.day)
        for act, (label, emoji) in ACTIVITES.items():
            present = data.get((self.uid, act), (None, False))[1]
            btn = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.success if present
                                    else discord.ButtonStyle.secondary)
            btn.callback = self.make_callback(act)
            self.add_item(btn)

    def texte(self):
        return f"**{self.nom}** - {self.day:%d/%m} (vert = présence validée). Clique pour ajouter / enlever :"

    def make_callback(self, act):
        async def callback(interaction: discord.Interaction):
            if self.uid == interaction.user.id and not interaction.user.guild_permissions.administrator:
                return await interaction.response.send_message("❌ Tu ne peux pas valider ta propre présence.",
                                                               ephemeral=True, delete_after=EFFACE_APRES)
            corriger_activite(self.day, self.uid, act, interaction.user.id)
            self.rebuild()
            await interaction.response.edit_message(content=self.texte(), view=self)
            await refresh_activites(self.day)
        return callback


class CorrigerSelect(discord.ui.Select):
    def __init__(self, day, chunk, index, total):
        self.day = day
        self.noms = {uid: nom_propre(name) or str(uid) for uid, name in chunk}
        super().__init__(
            placeholder="Choisis le membre..." if total == 1 else f"Membres - liste {index}/{total}",
            options=[discord.SelectOption(label=nom[:100], value=str(uid)) for uid, nom in self.noms.items()])

    async def callback(self, interaction: discord.Interaction):
        uid = int(self.values[0])
        view = CorrigerMembreView(self.day, uid, discord.utils.escape_markdown(self.noms[uid]))
        await interaction.response.edit_message(content=view.texte(), view=view)


class CorrigerView(discord.ui.View):
    def __init__(self, day, users):
        super().__init__(timeout=180)
        chunks = [users[i:i + 25] for i in range(0, len(users), 25)][:5]   # limite Discord : 125 membres
        for i, chunk in enumerate(chunks, 1):
            self.add_item(CorrigerSelect(day, chunk, i, len(chunks)))


class AttenteSelect(discord.ui.Select):
    """Liste à choix multiples des présences en attente (25 max par liste)."""

    def __init__(self, chunk, noms, index, total):
        options = []
        for day, uid, act, quand in chunk:
            label, emoji = ACTIVITES.get(act, (act, "❔"))
            options.append(discord.SelectOption(
                label=(noms.get(uid) or str(uid))[:100], value=f"{day.isoformat()}|{uid}|{act}", emoji=emoji,
                description=f"{label} - {day:%d/%m} à {quand.astimezone(TZ):%H:%M}"))
        super().__init__(placeholder="Choisis qui valider ou refuser..." if total == 1
                         else f"En attente - liste {index}/{total}",
                         options=options, min_values=0, max_values=len(options), row=index - 1)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()   # on garde juste la sélection, les boutons font le reste


class ValiderView(discord.ui.View):
    """Fenêtre privée d'un valideur : valider / refuser les présences en attente."""

    def __init__(self, valideur):
        super().__init__(timeout=300)
        self.valideur = valideur
        self.rebuild()

    def rebuild(self):
        self.clear_items()
        noms = {uid: nom_propre(name) for uid, name in get_members()}
        admin = self.valideur.guild_permissions.administrator
        # On ne valide pas sa propre présence (sauf admin)
        self.rows = [r for r in get_attente() if admin or r[1] != self.valideur.id]
        chunks = [self.rows[i:i + 25] for i in range(0, len(self.rows), 25)][:4]
        self.rows = [r for chunk in chunks for r in chunk]   # seulement ce qui est affiché
        self.listes = [AttenteSelect(chunk, noms, i, len(chunks)) for i, chunk in enumerate(chunks, 1)]
        if not self.listes:
            return
        for liste in self.listes:
            self.add_item(liste)
        for label, emoji, style, action in (
                ("Valider la sélection", "✅", discord.ButtonStyle.success, self.valider),
                ("Refuser la sélection", "❌", discord.ButtonStyle.danger, self.refuser),
                ("Tout valider", "⚡", discord.ButtonStyle.primary, self.tout_valider)):
            btn = discord.ui.Button(label=label, emoji=emoji, style=style, row=4)
            btn.callback = action
            self.add_item(btn)

    def texte(self, intro=""):
        if not self.rows:
            return f"{intro}✅ Plus rien à valider."
        return f"{intro}**{len(self.rows)} présence(s) en attente.** Choisis dans la liste, puis clique sur un bouton."

    def selection(self):
        choix = []
        for liste in self.listes:
            for v in liste.values:
                d, uid, act = v.split("|", 2)
                choix.append((date.fromisoformat(d), int(uid), act))
        return choix

    async def valider(self, interaction: discord.Interaction):
        await self.trancher(interaction, self.selection(), True)

    async def refuser(self, interaction: discord.Interaction):
        await self.trancher(interaction, self.selection(), False)

    async def tout_valider(self, interaction: discord.Interaction):
        await self.trancher(interaction, [r[:3] for r in self.rows], True)

    async def trancher(self, interaction: discord.Interaction, choix, ok):
        if not is_valideur(interaction.user):
            return await interaction.response.send_message("❌ Réservé aux valideurs.", ephemeral=True, delete_after=EFFACE_APRES)
        if not choix:
            return await interaction.response.send_message("❌ Choisis d'abord quelqu'un dans la liste.",
                                                           ephemeral=True, delete_after=EFFACE_APRES)
        faits = [ch for ch in choix if trancher_activite(*ch, ok, interaction.user.id)]
        self.rebuild()
        intro = f"{'✅' if ok else '❌'} {len(faits)} présence(s) {'validée(s)' if ok else 'refusée(s)'}.\n"
        # Quand il n'y a plus rien à valider, la fenêtre se ferme toute seule
        await interaction.response.edit_message(content=self.texte(intro), view=self,
                                                delete_after=None if self.rows else EFFACE_APRES)
        for day in {d for d, _u, _a in faits}:
            await refresh_activites(day)
        if ok:
            return
        for day, uid, act in faits:
            member = interaction.guild.get_member(uid)
            if member:
                label, emoji = ACTIVITES.get(act, (act, "❔"))
                try:
                    await member.send(f"❌ Ta présence {emoji} **{label}** du {day:%d/%m} a été refusée par "
                                      f"**{interaction.user.display_name}**.")
                except discord.HTTPException:
                    pass


class ActivitesView(discord.ui.View):
    """Tableau public : seulement les boutons des joueurs."""

    def __init__(self):
        super().__init__(timeout=None)
        for act, (label, emoji) in ACTIVITES.items():
            btn = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.success,
                                    custom_id=f"activite:{act}", row=0)
            btn.callback = self.make_callback(act)
            self.add_item(btn)

    @staticmethod
    def make_callback(act):
        async def callback(interaction: discord.Interaction):
            day = today()
            table = get_activite_table(day)
            if not table or table[1] != interaction.message.id:
                return await interaction.response.send_message(
                    "❌ Ce tableau est terminé, utilise celui d'aujourd'hui.", ephemeral=True, delete_after=EFFACE_APRES)
            if interaction.user.id not in {uid for uid, _n in get_members()}:
                return await interaction.response.send_message("❌ Tu ne fais pas partie des membres suivis.",
                                                               ephemeral=True, delete_after=EFFACE_APRES)
            resultat = declarer_activite(day, interaction.user.id, act)
            label, emoji = ACTIVITES[act]
            if resultat == "valide":
                return await interaction.response.send_message(
                    f"{emoji} **{label}** : ✅ déjà validée. Demande à un valideur si c'est une erreur.",
                    ephemeral=True, delete_after=EFFACE_APRES)
            # Pas de message à rejeter : le tableau se met à jour directement, c'est la confirmation
            await interaction.response.edit_message(embed=build_activites_embed(day), view=ActivitesView())
        return callback


class PanneauView(discord.ui.View):
    """Panneau du staff (gradés et valideurs), à poster dans un salon privé avec p!setpanneau."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Valider", emoji="✅", style=discord.ButtonStyle.primary,
                       custom_id="activite_outil:valider", row=1)
    async def valider(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_valideur(interaction.user):
            return await interaction.response.send_message("❌ Réservé aux valideurs.", ephemeral=True, delete_after=EFFACE_APRES)
        view = ValiderView(interaction.user)
        await interaction.response.send_message(view.texte(), view=view, ephemeral=True,
                                                delete_after=FERME_APRES if view.rows else EFFACE_APRES)

    @discord.ui.button(label="Corriger", emoji="✏️", style=discord.ButtonStyle.secondary,
                       custom_id="activite_outil:corriger", row=1)
    async def corriger(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_valideur(interaction.user):
            return await interaction.response.send_message("❌ Réservé aux valideurs.", ephemeral=True, delete_after=EFFACE_APRES)
        users = get_members()
        if not users:
            return await interaction.response.send_message("❌ Aucun membre suivi.", ephemeral=True, delete_after=EFFACE_APRES)
        await interaction.response.send_message("Qui veux-tu corriger ?", view=CorrigerView(today(), users),
                                                ephemeral=True, delete_after=FERME_APRES)

    @discord.ui.button(label="Semaine", emoji="📅", style=discord.ButtonStyle.secondary,
                       custom_id="activite_outil:semaine", row=1)
    async def semaine(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not (is_valideur(interaction.user) or is_grade(interaction.user)):
            return await interaction.response.send_message("❌ Réservé aux gradés.", ephemeral=True, delete_after=EFFACE_APRES)
        await interaction.response.send_message(embed=build_semaine_embed(), ephemeral=True,
                                                delete_after=FERME_APRES)

    @discord.ui.button(label="Rappel opération", emoji="📢", style=discord.ButtonStyle.secondary,
                       custom_id="presence:rappel", row=1)
    async def rappel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_grade(interaction.user):
            return await interaction.response.send_message("❌ Réservé aux gradés.", ephemeral=True, delete_after=EFFACE_APRES)
        await interaction.response.defer(ephemeral=True)

        day = today()
        with db() as c:
            c.execute("SELECT user_id FROM presences WHERE operation_date = %s", (day,))
            repondu = {row[0] for row in c.fetchall()}
        table = get_table(day)
        lien = (f"https://discord.com/channels/{interaction.guild.id}/{table[0]}/{table[1]}" if table
                else "dans le salon des présences")
        sent = 0
        for uid, _n in get_members():
            if uid in repondu:
                continue
            member = interaction.guild.get_member(uid)
            if not member:
                continue
            try:
                await member.send(f"⚠️ **Rappel présence - {NOM_SERVEUR}**\n"
                                  f"Tu n'as pas encore dit si tu seras là à l'opération de ce soir **{HEURE_OP}**.\n"
                                  f"Réponds ici : {lien}")
                sent += 1
            except discord.HTTPException:
                pass
        msg = await interaction.followup.send(f"✅ Rappel envoyé à **{sent}** membre(s).", ephemeral=True, wait=True)
        await msg.delete(delay=EFFACE_APRES)


class ValideursSelect(discord.ui.MentionableSelect):
    """Choix des valideurs : des rôles ET/OU des personnes (avec recherche)."""

    def __init__(self):
        genre = discord.SelectDefaultValueType
        actuels = ([discord.SelectDefaultValue(id=i, type=genre.role) for i in ids_config("valideur_role_ids")]
                   + [discord.SelectDefaultValue(id=i, type=genre.user) for i in ids_config("valideur_user_ids")])
        super().__init__(placeholder="Choisis des rôles et/ou des personnes...", min_values=0, max_values=25,
                         default_values=actuels[:25])

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Admin seulement.", ephemeral=True, delete_after=EFFACE_APRES)
        roles = [v for v in self.values if isinstance(v, discord.Role)]
        personnes = [v for v in self.values if not isinstance(v, discord.Role) and not v.bot]
        set_config("valideur_role_ids", ",".join(str(r.id) for r in roles))
        set_config("valideur_user_ids", ",".join(str(p.id) for p in personnes))
        liste = ", ".join(v.mention for v in roles + personnes) or "personne (seuls les admins peuvent valider)"
        texte = f"✅ Valideurs récolte / labo : {liste}"
        if any(r.is_default() for r in roles):
            texte += "\n⚠️ Tu as choisi @everyone : **tout le monde** peut valider !"
        await interaction.response.send_message(texte, ephemeral=True)


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setpanneau(ctx):
    """Poste ici le panneau du staff (à faire dans un salon privé)."""
    await ctx.send(embed=discord.Embed(
        title="🛠️ Présences - Panneau du staff",
        description=("**Récolte / Laboratoire** (valideurs)\n"
                     "✅ **Valider** : confirmer ou refuser les présences\n"
                     "✏️ **Corriger** : ajouter ou enlever quelqu'un\n"
                     "📅 **Semaine** : total de chacun\n\n"
                     f"**Opération de {HEURE_OP}** (gradés)\n"
                     "📢 **Rappel opération** : message privé à ceux qui n'ont pas répondu"),
        color=discord.Color.dark_gold()), view=PanneauView())


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setvalideurs(ctx):
    """Choisis qui peut valider les présences récolte / labo."""
    view = discord.ui.View(timeout=180)
    view.add_item(ValideursSelect())
    await ctx.send("Qui peut **valider** les présences récolte / labo ? (rôles et/ou personnes)\n"
                   "La liste choisie remplace l'ancienne. Les admins peuvent toujours valider.", view=view)


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setactivites(ctx):
    """Ce salon devient le salon récolte/labo (un tableau y sera posté chaque jour)."""
    set_config("activites_channel", ctx.channel.id)
    await create_daily_activites_table(force=True)
    await ctx.send("✅ Tableau récolte / laboratoire créé. Un nouveau sera posté ici chaque jour.", delete_after=10)
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


@bot.command()
@grade_only()
async def activites(ctx, semaines: int = 0):
    """p!activites -> totaux de la semaine | p!activites 1 -> la semaine dernière"""
    await ctx.send(embed=build_semaine_embed(max(0, min(semaines, 52))))


# ==================== WARNS ====================
# Règle simple : chaque warn dure WARN_EXPIRATION_JOURS jours, puis disparaît tout seul.
# À WARN_MAX warns en même temps -> c'est terminé.
# 3 façons de warn : clic droit sur le joueur > Applications > Warn  |  /warn  |  p!warn @membre raison

def warns_actifs(user_id, guild_id):
    """Warns encore valables, du plus récent au plus ancien : (id, raison, modérateur, date)."""
    with db() as c:
        c.execute("""
            SELECT id, reason, moderator_id,
                   to_char((warned_at AT TIME ZONE current_setting('TimeZone')) AT TIME ZONE 'Europe/Paris',
                           'DD/MM HH24:MI')
            FROM warns
            WHERE user_id = %s AND guild_id = %s
              AND warned_at > LOCALTIMESTAMP - make_interval(days => %s)
            ORDER BY warned_at DESC
        """, (user_id, guild_id, WARN_EXPIRATION_JOURS))
        return c.fetchall()


def erreur_warn(author, member):
    """Retourne un message d'erreur si `author` ne peut pas warn `member`, sinon None."""
    if member.bot or member == author:
        return "❌ Impossible de warn ce membre."
    if member.top_role >= author.top_role and author != member.guild.owner:
        return "❌ Tu ne peux pas warn quelqu'un de ton grade ou au-dessus."
    return None


async def donner_warn(author, member, raison):
    """Enregistre le warn, prévient le joueur en MP, et retourne le texte de l'annonce."""
    with db() as c:
        c.execute("INSERT INTO warns (user_id, guild_id, moderator_id, reason) VALUES (%s, %s, %s, %s)",
                  (member.id, member.guild.id, author.id, raison))
    n = len(warns_actifs(member.id, member.guild.id))

    if n >= WARN_MAX:
        texte = f"⛔ {member.mention} a **{n}/{WARN_MAX} warns** : c'est terminé."
    elif n == WARN_MAX - 1:
        texte = f"🚨 {member.mention} a **{n}/{WARN_MAX} warns**. Au prochain, c'est terminé."
    else:
        texte = f"⚠️ {member.mention} a reçu un warn (**{n}/{WARN_MAX}**)."

    try:
        await member.send(f"⚠️ Tu as reçu un warn sur **{member.guild.name}** ({n}/{WARN_MAX}).\n"
                          f"**Raison :** {raison}\n"
                          f"Il disparaîtra tout seul dans {WARN_EXPIRATION_JOURS} jours.")
    except discord.HTTPException:
        pass
    return f"{texte}\n**Raison :** {raison}\n*Par {author.mention}*"


def embed_warns_membre(member):
    rows = warns_actifs(member.id, member.guild.id)
    if not rows:
        return discord.Embed(description=f"✅ {member.mention} n'a aucun warn.", color=discord.Color.green())
    lignes = [f"• **{quand}** : {raison} (par <@{mod}>)" for _id, raison, mod, quand in rows]
    return discord.Embed(title=f"📋 {member.display_name} : {len(rows)}/{WARN_MAX} warns",
                         description="\n".join(lignes)[:4000], color=discord.Color.orange())


def embed_warns_tous(guild):
    with db() as c:
        c.execute("""
            SELECT user_id, COUNT(*) FROM warns
            WHERE guild_id = %s AND warned_at > LOCALTIMESTAMP - make_interval(days => %s)
            GROUP BY user_id ORDER BY COUNT(*) DESC
        """, (guild.id, WARN_EXPIRATION_JOURS))
        rows = c.fetchall()
    if not rows:
        return discord.Embed(description="✅ Personne n'a de warn en ce moment.", color=discord.Color.green())
    lignes = [f"{'⛔' if n >= WARN_MAX else '⚠️'} <@{uid}> : **{n}/{WARN_MAX}**" for uid, n in rows]
    return discord.Embed(title="📋 Warns en cours", description="\n".join(lignes)[:4000],
                         color=discord.Color.orange())


async def warn_depuis_interaction(interaction: discord.Interaction, member: discord.Member, raison: str):
    """Utilisé par le clic droit et par /warn : annonce dans le salon des warns, confirme en privé."""
    await interaction.response.defer(ephemeral=True)
    texte = await donner_warn(interaction.user, member, raison)
    salon = bot.get_channel(WARN_CHANNEL_ID) if WARN_CHANNEL_ID else None
    await (salon or interaction.channel).send(texte)
    ou = f" (annoncé dans {salon.mention})" if salon else ""
    await interaction.followup.send(f"✅ Warn donné à {member.mention}{ou}.", ephemeral=True)


class WarnModal(discord.ui.Modal):
    """Petite fenêtre qui demande la raison du warn."""

    raison = discord.ui.TextInput(label="Raison du warn", style=discord.TextStyle.paragraph,
                                  placeholder="ex : absent à l'opération sans prévenir", max_length=300)

    def __init__(self, member: discord.Member):
        super().__init__(title=f"⚠️ Warn : {member.display_name}"[:45])
        self.member = member

    async def on_submit(self, interaction: discord.Interaction):
        await warn_depuis_interaction(interaction, self.member, self.raison.value.strip())


# --- Clic droit sur un joueur > Applications ---
@app_commands.context_menu(name="Warn")
@app_commands.guild_only()
async def menu_warn(interaction: discord.Interaction, member: discord.Member):
    if not is_grade(interaction.user):
        return await interaction.response.send_message("❌ Réservé aux gradés.", ephemeral=True)
    erreur = erreur_warn(interaction.user, member)
    if erreur:
        return await interaction.response.send_message(erreur, ephemeral=True)
    await interaction.response.send_modal(WarnModal(member))


@app_commands.context_menu(name="Voir les warns")
@app_commands.guild_only()
async def menu_voir_warns(interaction: discord.Interaction, member: discord.Member):
    if not is_grade(interaction.user):
        return await interaction.response.send_message("❌ Réservé aux gradés.", ephemeral=True)
    await interaction.response.send_message(embed=embed_warns_membre(member), ephemeral=True)


# --- Commandes / (Discord propose la liste des membres pendant qu'on tape) ---
@bot.tree.command(name="warn", description="Donner un warn à un membre")
@app_commands.guild_only()
@app_commands.describe(membre="Le membre à warn", raison="La raison du warn")
async def slash_warn(interaction: discord.Interaction, membre: discord.Member, raison: str):
    if not is_grade(interaction.user):
        return await interaction.response.send_message("❌ Réservé aux gradés.", ephemeral=True)
    erreur = erreur_warn(interaction.user, membre)
    if erreur:
        return await interaction.response.send_message(erreur, ephemeral=True)
    await warn_depuis_interaction(interaction, membre, raison[:300])


@bot.tree.command(name="warns", description="Voir les warns en cours (de tout le monde ou d'un membre)")
@app_commands.guild_only()
@app_commands.describe(membre="Laisse vide pour voir tout le monde")
async def slash_warns(interaction: discord.Interaction, membre: discord.Member = None):
    if not is_grade(interaction.user):
        return await interaction.response.send_message("❌ Réservé aux gradés.", ephemeral=True)
    embed = embed_warns_membre(membre) if membre else embed_warns_tous(interaction.guild)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="unwarn", description="Retirer le dernier warn d'un membre")
@app_commands.guild_only()
@app_commands.describe(membre="Le membre")
async def slash_unwarn(interaction: discord.Interaction, membre: discord.Member):
    if not is_grade(interaction.user):
        return await interaction.response.send_message("❌ Réservé aux gradés.", ephemeral=True)
    await interaction.response.send_message(retirer_warn(membre))


def retirer_warn(member):
    rows = warns_actifs(member.id, member.guild.id)
    if not rows:
        return f"❌ {member.mention} n'a aucun warn."
    with db() as c:
        c.execute("DELETE FROM warns WHERE id = %s", (rows[0][0],))
    return f"✅ Dernier warn de {member.mention} retiré (**{len(rows) - 1}/{WARN_MAX}**)."


# --- Anciennes commandes p! (toujours disponibles) ---
@bot.command()
@grade_only()
@in_warn_channel()
async def warn(ctx, member: discord.Member, *, raison: str = "Aucune raison"):
    """p!warn @membre raison"""
    erreur = erreur_warn(ctx.author, member)
    if erreur:
        return await ctx.send(erreur)
    await ctx.send(await donner_warn(ctx.author, member, raison))


@bot.command()
@grade_only()
@in_warn_channel()
async def warns(ctx, member: discord.Member = None):
    """p!warns -> tout le monde | p!warns @membre -> le détail"""
    await ctx.send(embed=embed_warns_membre(member) if member else embed_warns_tous(ctx.guild))


@bot.command()
@grade_only()
@in_warn_channel()
async def unwarn(ctx, member: discord.Member):
    """p!unwarn @membre -> retire son dernier warn"""
    await ctx.send(retirer_warn(member))


# ==================== CHOIX DES RÔLES ====================
class RoleMenu(discord.ui.Select):
    """mode "membres" : le rôle des joueurs suivis. mode "grades" : les rôles des gradés."""

    def __init__(self, chunk, total, index, mode):
        self.mode = mode
        self.chunk_ids = {r.id for r in chunk}
        actuels = ids_config("grade_role_ids" if mode == "grades" else "role_ids")
        options = [discord.SelectOption(label=f"{r.name} ({len(r.members)})"[:100], value=str(r.id),
                                        default=(r.id in actuels)) for r in chunk]
        nom = "Rôles des gradés" if mode == "grades" else "Rôle des joueurs suivis"
        placeholder = f"{nom}..." if total == 1 else f"{nom} - liste {index}/{total}"
        if mode == "grades":
            super().__init__(placeholder=placeholder, options=options, min_values=0, max_values=len(options))
        else:
            super().__init__(placeholder=placeholder, options=options, min_values=1, max_values=1)

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("❌ Admin seulement.", ephemeral=True)

        if self.mode == "grades":
            ids = (ids_config("grade_role_ids") - self.chunk_ids) | {int(v) for v in self.values}
            set_config("grade_role_ids", ",".join(map(str, ids)))
            noms = [r.name for r in (interaction.guild.get_role(i) for i in ids) if r]
            return await interaction.response.send_message(
                f"✅ Rôles gradés : {', '.join(f'**{n}**' for n in noms) or 'aucun'}", ephemeral=True)

        role = interaction.guild.get_role(int(self.values[0]))
        if not role:
            return await interaction.response.send_message("❌ Rôle introuvable.", ephemeral=True)
        set_config("role_ids", role.id)
        set_config("guild_id", interaction.guild.id)
        await interaction.response.edit_message(content="⏳ Synchronisation...", view=None)
        await sync_members()
        await refresh_tableau(today())
        await refresh_activites(today())
        await interaction.edit_original_response(
            content=f"✅ Rôle suivi : **{role.name}** → **{len(get_members())}** membre(s).")


class RoleChoisir(discord.ui.View):
    def __init__(self, guild: discord.Guild, mode):
        super().__init__(timeout=180)
        roles = [r for r in reversed(guild.roles) if not r.is_default() and not r.managed]
        chunks = [roles[i:i + 25] for i in range(0, len(roles), 25)][:5]
        for i, chunk in enumerate(chunks, 1):
            self.add_item(RoleMenu(chunk, len(chunks), i, mode))


# ==================== COMMANDES ADMIN ====================
@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setpresence(ctx):
    """Ce salon devient le salon des présences (le tableau y sera posté chaque jour automatiquement)."""
    set_config("tableau_channel", ctx.channel.id)
    set_config("guild_id", ctx.guild.id)
    await create_daily_presence_table(force=True)
    await ctx.send("✅ Tableau de présence créé. Un nouveau sera posté ici chaque jour à minuit.", delete_after=10)
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setrole(ctx):
    """Choisis le rôle des joueurs qui doivent répondre aux présences."""
    await ctx.send("Choisis le rôle des joueurs suivis (nombre de membres entre parenthèses) :",
                   view=RoleChoisir(ctx.guild, "membres"))


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def setgrade(ctx):
    """Choisis les rôles des gradés (rappel, stats, warns...)."""
    await ctx.send("Choisis le ou les rôles des **gradés** :", view=RoleChoisir(ctx.guild, "grades"))


@bot.command()
@commands.guild_only()
@commands.has_permissions(administrator=True)
async def reset(ctx, confirm: str = None):
    day = today()
    if confirm != "confirm":
        return await ctx.send(f"⚠️ Pour effacer toutes les présences d'aujourd'hui, tape `p!reset confirm`.")
    with db() as c:
        c.execute("DELETE FROM presences WHERE operation_date = %s", (day,))
    await ctx.send("🗑️ Présences du jour réinitialisées.")
    await refresh_tableau(day)


# ==================== COMMANDES GRADÉS ====================
@bot.command()
@grade_only()
async def sync(ctx):
    roles = find_roles(ctx.guild)
    if not roles:
        return await ctx.send("❌ Rôle introuvable. Un admin doit taper `p!setrole`.")
    await sync_members()
    await refresh_tableau(today())
    await refresh_activites(today())
    await ctx.send(f"✅ Synchronisé : **{len(get_members())}** membre(s) via : {', '.join(r.name for r in roles)}")


@bot.command()
@grade_only()
async def forceupdate(ctx):
    await refresh_tableau(today())
    await refresh_activites(today())
    await ctx.send("✅ Tableau mis à jour.")


@bot.command()
@grade_only()
async def listusers(ctx):
    users = get_members()
    if not users:
        return await ctx.send("Aucun membre suivi.")
    desc = "\n".join(f"• **{discord.utils.escape_markdown(nom_propre(n) or str(uid))}** (`{uid}`)"
                     for uid, n in users)
    await ctx.send(embed=discord.Embed(title=f"👥 Membres suivis ({len(users)})", description=desc[:4000],
                                       color=discord.Color.blurple()))


@bot.command()
@grade_only()
async def stats(ctx):
    day = today()
    with db() as c:
        c.execute("SELECT status, COUNT(*) FROM presences WHERE operation_date = %s GROUP BY status", (day,))
        s = dict(c.fetchall())
    total = len(get_members())
    repondu = sum(s.values())
    embed = discord.Embed(title=f"📊 Présences du {day:%d/%m}", color=discord.Color.gold())
    embed.add_field(name="✅ Présents", value=s.get("present", 0))
    embed.add_field(name="⏰ En retard", value=s.get("late", 0))
    embed.add_field(name="❌ Absents", value=s.get("absent", 0))
    embed.set_footer(text=f"{repondu}/{total} ont répondu")
    await ctx.send(embed=embed)


@bot.command()
@grade_only()
async def history(ctx, days: int = 7):
    days = max(1, min(days, 31))
    with db() as c:
        c.execute("""
            SELECT operation_date,
                   COUNT(*) FILTER (WHERE status = 'present'),
                   COUNT(*) FILTER (WHERE status = 'late'),
                   COUNT(*) FILTER (WHERE status = 'absent')
            FROM presences WHERE operation_date > %s
            GROUP BY operation_date ORDER BY operation_date DESC
        """, (today() - timedelta(days=days),))
        rows = c.fetchall()
    embed = discord.Embed(title=f"📅 Présences des {days} derniers jours", color=discord.Color.gold())
    lignes = [f"**{d:%d/%m}** : ✅ {p} · ⏰ {l} · ❌ {a}" for d, p, l, a in rows]
    embed.description = "\n".join(lignes) or "Aucune donnée."
    await ctx.send(embed=embed)


@bot.command()
@grade_only()
async def absences(ctx, member: discord.Member, days: int = 30):
    """p!absences @membre [jours] -> le détail d'un membre."""
    days = max(1, min(days, 90))
    with db() as c:
        c.execute("""SELECT operation_date, status, note FROM presences
                     WHERE user_id = %s AND operation_date > %s ORDER BY operation_date DESC""",
                  (member.id, today() - timedelta(days=days)))
        rows = c.fetchall()
    compte = {k: sum(1 for _d, s, _n in rows if s == k) for k in STATUTS}
    lignes = [f"**{d:%d/%m}** : {STATUTS[s][0]} {STATUTS[s][1]}" + (f" ({n})" if n else "")
              for d, s, n in rows if s in STATUTS]
    embed = discord.Embed(title=f"📋 {member.display_name} - {days} derniers jours",
                          description="\n".join(lignes)[:4000] or "Aucune réponse.", color=discord.Color.gold())
    embed.set_footer(text=" · ".join(f"{STATUTS[k][0]} {compte[k]}" for k in STATUTS))
    await ctx.send(embed=embed)


@bot.command(name="aide", aliases=["commands"])
async def aide(ctx):
    embed = discord.Embed(title=f"📜 Commandes du bot {NOM_SERVEUR}", color=discord.Color.blurple())
    embed.add_field(name="Configuration (admin)",
                    value="`p!setpresence` · `p!setactivites` · `p!setvalideurs` · `p!setpanneau` · `p!setrole` · `p!setgrade` · `p!reset confirm`", inline=False)
    embed.add_field(name="Présence (gradés)",
                    value="`p!stats` · `p!history [jours]` · `p!absences @membre [jours]`\n"
                          "`p!listusers` · `p!sync` · `p!forceupdate`", inline=False)
    embed.add_field(name="Récolte / Laboratoire (gradés)",
                    value="`p!activites` (cette semaine) · `p!activites 1` (semaine dernière)", inline=False)
    embed.add_field(name="Warns (gradés)",
                    value="**Clic droit sur le joueur → Applications → Warn** (le plus simple)\n"
                          "`/warn` · `/warns` · `/unwarn`\n"
                          "ou `p!warn @membre raison` · `p!warns` · `p!unwarn @membre`", inline=False)
    await ctx.send(embed=embed)


@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return
    if isinstance(error, commands.NoPrivateMessage):
        return await ctx.send("❌ Cette commande marche seulement sur le serveur.")
    if isinstance(error, commands.MissingPermissions):
        return await ctx.send("❌ Admin seulement.")
    if isinstance(error, commands.CheckFailure):
        if str(error) == "grade":
            await ctx.send("❌ Réservé aux gradés.")
        return
    if isinstance(error, (commands.MissingRequiredArgument, commands.BadArgument)):
        return await ctx.send(f"❌ Utilisation incorrecte. Tape `p!aide`.")
    print(f"Erreur commande {ctx.command}: {error!r}")
    await ctx.send("❌ Erreur interne, réessaie dans un instant.")


# ==================== TÂCHES AUTOMATIQUES ====================
@tasks.loop(minutes=5)
async def tableau_du_jour():
    """Toutes les 5 min : si le tableau du jour (heure de Paris) n'existe pas encore, on le crée.
    Marche même si le bot était éteint à minuit."""
    try:
        await create_daily_presence_table()
    except Exception as e:
        print(f"Erreur tableau_du_jour: {e!r}")
    try:
        await create_daily_activites_table()
    except Exception as e:
        print(f"Erreur tableau récolte/labo: {e!r}")


@tasks.loop(minutes=10)
async def auto_sync():
    try:
        await sync_members()
    except Exception as e:
        print(f"Erreur auto_sync: {e!r}")


_commandes_sync = False


@bot.event
async def on_ready():
    global _commandes_sync
    print(f"✅ {bot.user} est en ligne ! Serveurs : {', '.join(g.name for g in bot.guilds)}")
    if not _commandes_sync:
        # Envoie le clic droit "Warn" et les commandes / à Discord (immédiat, serveur par serveur)
        _commandes_sync = True
        for g in bot.guilds:
            try:
                bot.tree.copy_global_to(guild=g)
                await bot.tree.sync(guild=g)
                print(f"✅ Commandes / et clic droit installés sur {g.name}")
            except Exception as e:
                print(f"⚠️ Impossible d'installer les commandes sur {g.name} : {e!r}")
    if not auto_sync.is_running():
        auto_sync.start()
    if not tableau_du_jour.is_running():
        tableau_du_jour.start()
    # Met les boutons des tableaux du jour à jour après un changement de code
    await refresh_tableau(today())
    await refresh_activites(today())


# ==================== DÉMARRAGE ====================
_lock_conn = None


def wait_for_single_instance():
    """Évite que l'ancienne et la nouvelle version tournent en même temps pendant un redéploiement Railway."""
    global _lock_conn
    _lock_conn = psycopg2.connect(os.getenv("DATABASE_URL"))
    _lock_conn.autocommit = True
    cur = _lock_conn.cursor()
    while True:
        cur.execute("SELECT pg_try_advisory_lock(%s)", (LOCK_ID,))
        if cur.fetchone()[0]:
            return
        print("⏳ Une autre instance du bot est encore active, j'attends...")
        _time.sleep(5)


if __name__ == "__main__":
    token = os.getenv("TOKEN")
    if token:
        wait_for_single_instance()
        migrate_database()
        bot.run(token)
    else:
        print("❌ TOKEN manquant dans les variables d'environnement.")
