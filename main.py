import os
import sqlite3
from pathlib import Path
from datetime import datetime, timedelta, timezone
from threading import Thread

import discord
from discord import app_commands
from discord.ext import commands, tasks

from fastapi import FastAPI, Header, HTTPException
import uvicorn


# =========================
# CONFIG
# =========================

TOKEN = os.getenv("DISCORD_TOKEN")

ROBLOX_API_KEY = os.getenv(
    "ROBLOX_API_KEY"
)

DATABASE_PATH = Path(
    os.getenv(
        "DATABASE_PATH",
        "/data/moderation.sqlite3"
    )
)


STRIKE_LIFETIME_DAYS = 30
STRIKE_LIMIT = 3



# =========================
# INTENTS
# =========================

intents = discord.Intents.default()

intents.guilds = True
intents.members = True



# =========================
# HELPERS
# =========================

def utc_now():

    return datetime.now(
        timezone.utc
    )



def discord_time(value):

    if not value:

        return "Never"

    return (
        f"<t:{int(value.timestamp())}:F>"
    )



# =========================
# DATABASE
# =========================

class Database:


    def __init__(self, path):

        path.parent.mkdir(
            parents=True,
            exist_ok=True
        )

        self.conn = sqlite3.connect(
            path,
            check_same_thread=False
        )

        self.conn.row_factory = sqlite3.Row

        self.conn.execute(
            "PRAGMA journal_mode=WAL"
        )

        self.create_tables()



    def create_tables(self):

        self.conn.executescript(
        """

        CREATE TABLE IF NOT EXISTS guild_config (

            guild_id INTEGER PRIMARY KEY,

            log_channel_id INTEGER

        );



        CREATE TABLE IF NOT EXISTS strikes (

            id INTEGER PRIMARY KEY AUTOINCREMENT,

            guild_id INTEGER NOT NULL,

            user_id INTEGER NOT NULL,

            moderator_id INTEGER NOT NULL,

            reason TEXT NOT NULL,

            proof_url TEXT NOT NULL,

            created_at TEXT NOT NULL,

            expires_at TEXT NOT NULL,

            removed_at TEXT

        );



        CREATE TABLE IF NOT EXISTS roblox_bans (

            id INTEGER PRIMARY KEY AUTOINCREMENT,

            guild_id INTEGER NOT NULL,

            roblox_id INTEGER NOT NULL,

            game_reason TEXT NOT NULL,

            private_reason TEXT NOT NULL,

            duration TEXT NOT NULL,

            expires_at TEXT,

            permanent INTEGER DEFAULT 0,

            proof_url TEXT NOT NULL,

            moderator_id INTEGER NOT NULL,

            active INTEGER DEFAULT 1,

            created_at TEXT NOT NULL

        );



        CREATE TABLE IF NOT EXISTS restrictions (

            id INTEGER PRIMARY KEY AUTOINCREMENT,

            guild_id INTEGER NOT NULL,

            command TEXT NOT NULL,

            role_id INTEGER NOT NULL

        );



        CREATE TABLE IF NOT EXISTS moderation_logs (

            id INTEGER PRIMARY KEY AUTOINCREMENT,

            guild_id INTEGER NOT NULL,

            action TEXT NOT NULL,

            user_id INTEGER,

            moderator_id INTEGER NOT NULL,

            reason TEXT NOT NULL,

            proof_url TEXT,

            created_at TEXT NOT NULL

        );

        """
        )

        self.conn.commit()



db = Database(
    DATABASE_PATH
)
# =========================
# DATABASE METHODS
# =========================


def set_log_channel(
    guild_id,
    channel_id
):

    db.conn.execute(
        """
        INSERT INTO guild_config
        (
            guild_id,
            log_channel_id
        )

        VALUES (?, ?)

        ON CONFLICT(guild_id)

        DO UPDATE SET
        log_channel_id=excluded.log_channel_id
        """,
        (
            guild_id,
            channel_id
        )
    )

    db.conn.commit()



def get_log_channel(
    guild_id
):

    row = db.conn.execute(
        """
        SELECT log_channel_id
        FROM guild_config
        WHERE guild_id=?
        """,
        (
            guild_id,
        )
    ).fetchone()


    if row:

        return row["log_channel_id"]

    return None



# =========================
# STRIKE FUNCTIONS
# =========================


def add_strike(
    guild_id,
    user_id,
    moderator_id,
    reason,
    proof
):

    created = utc_now()

    expires = (
        created
        +
        timedelta(
            days=STRIKE_LIFETIME_DAYS
        )
    )


    cur = db.conn.execute(
        """
        INSERT INTO strikes
        (
            guild_id,
            user_id,
            moderator_id,
            reason,
            proof_url,
            created_at,
            expires_at
        )

        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            guild_id,
            user_id,
            moderator_id,
            reason,
            proof,
            created.isoformat(),
            expires.isoformat()
        )
    )


    db.conn.commit()

    return cur.lastrowid, expires



def active_strikes(
    guild_id,
    user_id
):

    return db.conn.execute(
        """
        SELECT *

        FROM strikes

        WHERE guild_id=?

        AND user_id=?

        AND removed_at IS NULL

        AND expires_at > ?

        ORDER BY id ASC
        """,
        (
            guild_id,
            user_id,
            utc_now().isoformat()
        )
    ).fetchall()



def remove_strike(
    guild_id,
    strike_id
):

    row = db.conn.execute(
        """
        SELECT *

        FROM strikes

        WHERE id=?

        AND guild_id=?

        AND removed_at IS NULL
        """,
        (
            strike_id,
            guild_id
        )
    ).fetchone()


    if not row:

        return None



    db.conn.execute(
        """
        UPDATE strikes

        SET removed_at=?

        WHERE id=?
        """,
        (
            utc_now().isoformat(),
            strike_id
        )
    )

    db.conn.commit()

    return row



def clear_strikes(
    guild_id,
    user_id
):

    cur = db.conn.execute(
        """
        UPDATE strikes

        SET removed_at=?

        WHERE guild_id=?

        AND user_id=?

        AND removed_at IS NULL
        """,
        (
            utc_now().isoformat(),
            guild_id,
            user_id
        )
    )


    db.conn.commit()

    return cur.rowcount



def expire_strikes():

    db.conn.execute(
        """
        UPDATE strikes

        SET removed_at=expires_at

        WHERE removed_at IS NULL

        AND expires_at <= ?
        """,
        (
            utc_now().isoformat(),
        )
    )

    db.conn.commit()



# =========================
# BOT SETUP
# =========================


class ModerationBot(
    commands.Bot
):


    def __init__(self):

        super().__init__(
            command_prefix="!",
            intents=intents
        )



    async def setup_hook(self):

        expire_task.start()

        await self.tree.sync()



bot = ModerationBot()



# =========================
# TASKS
# =========================


@tasks.loop(
    hours=1
)
async def expire_task():

    expire_strikes()



@expire_task.before_loop
async def before_expire():

    await bot.wait_until_ready()



# =========================
# LOGGING
# =========================


async def send_log(
    guild,
    embed
):

    channel_id = get_log_channel(
        guild.id
    )


    if not channel_id:

        return


    channel = guild.get_channel(
        channel_id
    )


    if channel:

        await channel.send(
            embed=embed
        )



# =========================
# /SETUP
# =========================


@bot.tree.command(
    name="setup",
    description="Set moderation log channel"
)
@app_commands.checks.has_permissions(
    administrator=True
)
async def setup_command(
    interaction: discord.Interaction,
    channel: discord.TextChannel
):

    set_log_channel(
        interaction.guild.id,
        channel.id
    )


    await interaction.response.send_message(
        f"Logs set to {channel.mention}",
        ephemeral=True
    )
# =========================
# REMOVE MEMBER ROLES
# =========================

async def remove_roles(
    member,
    reason
):

    bot_member = member.guild.me

    if not bot_member:

        return []



    roles = [

        role

        for role in member.roles

        if role != member.guild.default_role

        and not role.managed

        and role < bot_member.top_role

    ]


    if roles:

        await member.remove_roles(
            *roles,
            reason=reason
        )


    return roles




# =========================
# /STRIKE
# =========================


@bot.tree.command(
    name="strike",
    description="Give a member a strike"
)
@app_commands.describe(

    member="Member receiving strike",

    reason="Reason",

    proof="Required image proof"

)
@app_commands.checks.has_permissions(
    moderate_members=True
)
async def strike(

    interaction: discord.Interaction,

    member: discord.Member,

    reason: str,

    proof: discord.Attachment

):


    if not proof.content_type or not proof.content_type.startswith("image/"):

        await interaction.response.send_message(

            "Proof must be an image.",

            ephemeral=True

        )

        return



    strike_id, expires = add_strike(

        interaction.guild.id,

        member.id,

        interaction.user.id,

        reason,

        proof.url

    )



    strikes = active_strikes(

        interaction.guild.id,

        member.id

    )


    count = len(strikes)



    removed_roles = []



    if count >= STRIKE_LIMIT:

        try:

            removed_roles = await remove_roles(

                member,

                "Reached strike limit"

            )

        except discord.HTTPException:

            pass




    try:

        dm = discord.Embed(

            title="You received a strike",

            color=discord.Color.orange()

        )


        dm.add_field(

            name="Reason",

            value=reason

        )


        dm.add_field(

            name="Active strikes",

            value=f"{count}/{STRIKE_LIMIT}"

        )


        dm.add_field(

            name="Expires",

            value=discord_time(expires)

        )


        await member.send(
            embed=dm
        )


    except discord.HTTPException:

        pass




    embed = discord.Embed(

        title=f"STRIKE #{strike_id}",

        color=discord.Color.orange(),

        timestamp=utc_now()

    )


    embed.add_field(

        name="Member",

        value=member.mention

    )


    embed.add_field(

        name="Reason",

        value=reason,

        inline=False

    )


    embed.add_field(

        name="Strikes",

        value=f"{count}/{STRIKE_LIMIT}"

    )


    embed.add_field(

        name="Expires",

        value=discord_time(expires)

    )


    embed.set_image(
        url=proof.url
    )



    if removed_roles:

        embed.add_field(

            name="Roles removed",

            value=", ".join(
                r.name for r in removed_roles
            )[:1000]

        )



    await send_log(

        interaction.guild,

        embed

    )


    await interaction.response.send_message(

        f"{member.mention} now has {count}/{STRIKE_LIMIT} strikes.",

        ephemeral=True

    )





# =========================
# /STRIKES
# =========================


@bot.tree.command(
    name="strikes",
    description="View active strikes"
)
@app_commands.checks.has_permissions(
    moderate_members=True
)
async def strikes(

    interaction: discord.Interaction,

    member: discord.Member

):

    rows = active_strikes(

        interaction.guild.id,

        member.id

    )


    if not rows:

        await interaction.response.send_message(

            "No active strikes.",

            ephemeral=True

        )

        return



    text = ""


    for row in rows:

        text += (

            f"#{row['id']} - "

            f"{row['reason']}\n"

            f"Expires: {row['expires_at']}\n\n"

        )



    embed = discord.Embed(

        title=f"Strikes for {member}",

        description=text[:4000],

        color=discord.Color.orange()

    )


    await interaction.response.send_message(

        embed=embed,

        ephemeral=True

    )





# =========================
# /REMOVESTRIKE
# =========================


@bot.tree.command(
    name="removestrike",
    description="Remove a strike"
)
@app_commands.checks.has_permissions(
    moderate_members=True
)
async def removestrike(

    interaction: discord.Interaction,

    strike_id: int,

    reason: str

):


    row = remove_strike(

        interaction.guild.id,

        strike_id

    )


    if not row:

        await interaction.response.send_message(

            "Strike not found.",

            ephemeral=True

        )

        return



    await interaction.response.send_message(

        f"Removed strike #{strike_id}",

        ephemeral=True

    )





# =========================
# /CLEARSTRIKES
# =========================


@bot.tree.command(
    name="clearstrikes",
    description="Clear all strikes"
)
@app_commands.checks.has_permissions(
    moderate_members=True
)
async def clearstrikes(

    interaction: discord.Interaction,

    member: discord.Member,

    reason: str

):

    amount = clear_strikes(

        interaction.guild.id,

        member.id

    )


    await interaction.response.send_message(

        f"Cleared {amount} strikes from {member.mention}",

        ephemeral=True

    )
# =========================
# ROBLOX BAN FUNCTIONS
# =========================

BAN_LENGTHS = {

    "1 Hour": timedelta(hours=1),

    "2 Hours": timedelta(hours=2),

    "3 Hours": timedelta(hours=3),

    "1 Day": timedelta(days=1),

    "10 Days": timedelta(days=10),

    "1 Month": timedelta(days=30),

    "Forever": None

}



def create_roblox_ban(

    guild_id,

    roblox_id,

    game_reason,

    private_reason,

    duration,

    proof,

    moderator

):

    expires = None

    permanent = False



    if BAN_LENGTHS[duration] is None:

        permanent = True

    else:

        expires = (
            utc_now()
            +
            BAN_LENGTHS[duration]
        )



    cur = db.conn.execute(

        """

        INSERT INTO roblox_bans

        (

            guild_id,

            roblox_id,

            game_reason,

            private_reason,

            duration,

            expires_at,

            permanent,

            proof_url,

            moderator_id,

            created_at

        )

        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)

        """,

        (

            guild_id,

            roblox_id,

            game_reason,

            private_reason,

            duration,

            expires.isoformat()
            if expires
            else None,

            1 if permanent else 0,

            proof,

            moderator,

            utc_now().isoformat()

        )

    )


    db.conn.commit()


    return cur.lastrowid




def get_roblox_ban(

    roblox_id

):

    return db.conn.execute(

        """

        SELECT *

        FROM roblox_bans

        WHERE roblox_id=?

        AND active=1

        AND

        (

            permanent=1

            OR expires_at > ?

        )

        ORDER BY id DESC

        LIMIT 1

        """,

        (

            roblox_id,

            utc_now().isoformat()

        )

    ).fetchone()




def remove_roblox_ban(

    roblox_id

):

    cur = db.conn.execute(

        """

        UPDATE roblox_bans

        SET active=0

        WHERE roblox_id=?

        AND active=1

        """,

        (

            roblox_id,

        )

    )


    db.conn.commit()


    return cur.rowcount





# =========================
# ROBLOX API
# =========================

api = FastAPI()



@api.get(
    "/roblox/bans/{user_id}"
)
async def check_roblox_ban(

    user_id: int,

    authorization: str | None = Header(
        default=None
    )

):


    if authorization != f"Bearer {ROBLOX_API_KEY}":

        raise HTTPException(
            status_code=401,
            detail="Invalid key"
        )



    ban = get_roblox_ban(
        user_id
    )



    if not ban:

        return {

            "banned": False

        }



    return {

        "banned": True,

        "reason": ban["game_reason"],

        "duration": ban["duration"],

        "expiresAt": ban["expires_at"],

        "permanent": bool(
            ban["permanent"]
        )

    }




def run_api():

    uvicorn.run(

        api,

        host="0.0.0.0",

        port=8000

    )




# =========================
# BAN AUTOCOMPLETE
# =========================


class BanDuration(

    app_commands.Transformer

):


    async def transform(

        self,

        interaction,

        value

    ):

        if value not in BAN_LENGTHS:

            raise ValueError(
                "Invalid duration"
            )


        return value



    @classmethod

    async def autocomplete(

        cls,

        interaction,

        current

    ):

        return [

            app_commands.Choice(

                name=x,

                value=x

            )

            for x in BAN_LENGTHS

            if current.lower()
            in x.lower()

        ]
# =========================
# /BAN
# =========================

@bot.tree.command(
    name="ban",
    description="Ban a player from the Roblox game"
)
@app_commands.describe(

    user_id="Roblox User ID",

    duration="How long the ban lasts",

    game_reason="Reason shown to the player in game",

    private_reason="Private staff reason",

    proof="Required screenshot proof"

)
@app_commands.checks.has_permissions(
    ban_members=True
)
async def ban(

    interaction: discord.Interaction,

    user_id: str,

    duration: BanDuration,

    game_reason: str,

    private_reason: str,

    proof: discord.Attachment

):


    try:

        roblox_id = int(user_id)

    except ValueError:

        await interaction.response.send_message(

            "Roblox ID must be numbers only.",

            ephemeral=True

        )

        return



    if not proof.content_type or not proof.content_type.startswith("image/"):

        await interaction.response.send_message(

            "Proof must be an image attachment.",

            ephemeral=True

        )

        return



    case_id = create_roblox_ban(

        interaction.guild.id,

        roblox_id,

        game_reason,

        private_reason,

        duration,

        proof.url,

        interaction.user.id

    )



    embed = discord.Embed(

        title=f"ROBLOX BAN • Case #{case_id}",

        color=discord.Color.red(),

        timestamp=utc_now()

    )


    embed.add_field(

        name="Roblox ID",

        value=str(roblox_id)

    )


    embed.add_field(

        name="Duration",

        value=duration

    )


    embed.add_field(

        name="Game Reason",

        value=game_reason,

        inline=False

    )


    embed.add_field(

        name="Private Reason",

        value=private_reason,

        inline=False

    )


    embed.add_field(

        name="Moderator",

        value=interaction.user.mention

    )


    embed.set_image(

        url=proof.url

    )



    await send_log(

        interaction.guild,

        embed

    )


    await interaction.response.send_message(

        f"Roblox user `{roblox_id}` has been banned for **{duration}**.",

        ephemeral=True

    )





# =========================
# /UNBAN
# =========================


@bot.tree.command(
    name="unban",
    description="Remove a Roblox game ban"
)
@app_commands.describe(

    user_id="Roblox User ID",

    reason="Reason for removing the ban"

)
@app_commands.checks.has_permissions(
    ban_members=True
)
async def unban(

    interaction: discord.Interaction,

    user_id: str,

    reason: str

):


    try:

        roblox_id = int(user_id)


    except ValueError:


        await interaction.response.send_message(

            "Invalid Roblox ID.",

            ephemeral=True

        )

        return




    removed = remove_roblox_ban(

        roblox_id

    )



    if removed == 0:

        await interaction.response.send_message(

            "That user has no active ban.",

            ephemeral=True

        )

        return




    embed = discord.Embed(

        title="ROBLOX BAN REMOVED",

        color=discord.Color.green(),

        timestamp=utc_now()

    )


    embed.add_field(

        name="Roblox ID",

        value=str(roblox_id)

    )


    embed.add_field(

        name="Reason",

        value=reason,

        inline=False

    )


    embed.add_field(

        name="Moderator",

        value=interaction.user.mention

    )



    await send_log(

        interaction.guild,

        embed

    )



    await interaction.response.send_message(

        "Ban removed.",

        ephemeral=True

    )
# =========================
# COMMAND ROLE RESTRICTIONS
# =========================


def add_command_restriction(

    guild_id,

    command,

    role_id

):

    db.conn.execute(

        """

        INSERT INTO restrictions

        (

            guild_id,

            command,

            role_id

        )

        VALUES (?, ?, ?)

        """,

        (

            guild_id,

            command,

            role_id

        )

    )

    db.conn.commit()




def remove_command_restriction(

    guild_id,

    command

):

    cur = db.conn.execute(

        """

        DELETE FROM restrictions

        WHERE guild_id=?

        AND command=?

        """,

        (

            guild_id,

            command

        )

    )


    db.conn.commit()


    return cur.rowcount




def has_command_role(

    interaction,

    command

):

    rows = db.conn.execute(

        """

        SELECT role_id

        FROM restrictions

        WHERE guild_id=?

        AND command=?

        """,

        (

            interaction.guild.id,

            command

        )

    ).fetchall()



    if not rows:

        return True



    allowed_roles = [

        r["role_id"]

        for r in rows

    ]



    return any(

        role.id in allowed_roles

        for role in interaction.user.roles

    )





async def check_command_role(

    interaction,

    command

):

    if has_command_role(

        interaction,

        command

    ):

        return True



    await interaction.response.send_message(

        "You do not have the required role to use this command.",

        ephemeral=True

    )


    return False






# =========================
# /RESTRICTROLE
# =========================


@bot.tree.command(

    name="restrictrole",

    description="Allow only a role to use a command"

)

@app_commands.describe(

    command="Command name without /",

    role="Role allowed to use it"

)

@app_commands.checks.has_permissions(

    administrator=True

)

async def restrictrole(

    interaction: discord.Interaction,

    command: str,

    role: discord.Role

):


    add_command_restriction(

        interaction.guild.id,

        command.lower(),

        role.id

    )



    await interaction.response.send_message(

        f"Only {role.mention} can use /{command}.",

        ephemeral=True

    )






# =========================
# /REMOVERESTRICT
# =========================


@bot.tree.command(

    name="removerestrict",

    description="Remove command role restriction"

)

@app_commands.checks.has_permissions(

    administrator=True

)

async def removerestrict(

    interaction: discord.Interaction,

    command: str

):


    removed = remove_command_restriction(

        interaction.guild.id,

        command.lower()

    )


    if removed:

        msg = "Restriction removed."

    else:

        msg = "No restriction found."



    await interaction.response.send_message(

        msg,

        ephemeral=True

    )





# =========================
# GENERIC MOD LOG
# =========================


async def create_log(

    interaction,

    title,

    description,

    color=discord.Color.blurple()

):


    embed = discord.Embed(

        title=title,

        description=description,

        color=color,

        timestamp=utc_now()

    )


    embed.add_field(

        name="Moderator",

        value=interaction.user.mention

    )


    await send_log(

        interaction.guild,

        embed

    )
# =========================
# LOG COMMANDS
# =========================


@bot.tree.command(
    name="logban",
    description="Log a ban with proof"
)
@app_commands.checks.has_permissions(
    ban_members=True
)
async def logban(

    interaction: discord.Interaction,

    username: str,

    reason: str,

    proof: discord.Attachment

):

    if not proof.content_type or not proof.content_type.startswith("image/"):

        await interaction.response.send_message(

            "Proof must be an image.",

            ephemeral=True

        )

        return



    await create_log(

        interaction,

        "BAN LOGGED",

        f"User: {username}\nReason: {reason}",

        discord.Color.red()

    )


    await interaction.response.send_message(

        "Ban logged.",

        ephemeral=True

    )





@bot.tree.command(
    name="logkick",
    description="Log a kick with proof"
)
@app_commands.checks.has_permissions(
    kick_members=True
)
async def logkick(

    interaction: discord.Interaction,

    username: str,

    reason: str,

    proof: discord.Attachment

):


    if not proof.content_type or not proof.content_type.startswith("image/"):

        await interaction.response.send_message(

            "Proof must be an image.",

            ephemeral=True

        )

        return



    await create_log(

        interaction,

        "KICK LOGGED",

        f"User: {username}\nReason: {reason}",

        discord.Color.orange()

    )


    await interaction.response.send_message(

        "Kick logged.",

        ephemeral=True

    )





@bot.tree.command(
    name="logwarn",
    description="Log a warning"
)
@app_commands.checks.has_permissions(
    moderate_members=True
)
async def logwarn(

    interaction: discord.Interaction,

    username: str,

    reason: str,

    proof: discord.Attachment | None = None

):


    await create_log(

        interaction,

        "WARNING LOGGED",

        f"User: {username}\nReason: {reason}",

        discord.Color.gold()

    )


    await interaction.response.send_message(

        "Warning logged.",

        ephemeral=True

    )





@bot.tree.command(
    name="lognote",
    description="Create a moderation note"
)
@app_commands.checks.has_permissions(
    moderate_members=True
)
async def lognote(

    interaction: discord.Interaction,

    username: str,

    note: str

):


    await create_log(

        interaction,

        "MOD NOTE",

        f"User: {username}\nNote: {note}"

    )


    await interaction.response.send_message(

        "Note saved.",

        ephemeral=True

    )





# =========================
# ERROR HANDLING
# =========================


@bot.tree.error
async def command_error(

    interaction,

    error

):


    if isinstance(

        error,

        app_commands.MissingPermissions

    ):

        await interaction.response.send_message(

            "You do not have permission to use this command.",

            ephemeral=True

        )

        return



    print(
        "Command error:",
        error
    )


    try:

        await interaction.response.send_message(

            "Something went wrong.",

            ephemeral=True

        )

    except:

        pass





# =========================
# READY
# =========================


@bot.event
async def on_ready():

    print(

        f"Logged in as {bot.user}"

    )
# =========================
# START EVERYTHING
# =========================


def start_api():

    thread = Thread(

        target=run_api,

        daemon=True

    )

    thread.start()





def main():

    if not TOKEN:

        raise RuntimeError(

            "DISCORD_TOKEN is missing."

        )


    start_api()


    bot.run(

        TOKEN

    )





if __name__ == "__main__":

    main()
