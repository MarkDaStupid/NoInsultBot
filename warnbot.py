import os
import json
import re
import unicodedata
import asyncio
from collections import defaultdict, deque
from pathlib import Path
from datetime import timedelta

import discord
from discord.ext import commands
from discord import app_commands

# =============== CONFIG ===============
# .env in same folder: DISCORD_TOKEN=your_token_here
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise RuntimeError("Missing DISCORD_TOKEN in environment / .env")

# Channel/Rules mention text used in messages (can be "<#1234567890>" to ping a channel)
RULES_MENTION = "📜｜rules"

# Warn system
STARTING_WARNS = 2
TIMEOUT_DURATION = timedelta(hours=1)

# Deletion timers
SOFT_WARN_DELETE_SECONDS = 10
HARD_WARN_DELETE_SECONDS = 60

# Roles that bypass the filter
BYPASS_ROLE_IDS: set[int] = set()  # e.g. {1234567890}

# Insult dictionaries (lowercase). You can edit freely.
INSULT_WORDS = {
    "bitch", "whore", "hoe", "slave", "faggot",
    "fuck", "bitchass", "dickhead", "cock", "cunt",
    "nigger", "nigga", "nga", "motherfucker", "mf", "dick",
}
INSULT_PHRASES = {
    "suck my", "jump off", "kill yourself", "kys",
    "shut the fuck up", "stfu", "fuck off", "shut up",
}

# Words we allow between phrase tokens (e.g., "shut [the] f*** [up]")
PHRASE_FILLERS = {"the", "that", "ya", "ur", "your", "freaking", "frickin",
                   "friggin", "fucking", "fuckin", "damn", "mf"}

# Data persistence file
DATA_FILE = Path("warn_data.json")
# ============= END CONFIG =============

INTENTS = discord.Intents.default()
INTENTS.message_content = True
INTENTS.guilds = True
INTENTS.members = True

bot = commands.Bot(command_prefix="!", intents=INTENTS)

# ------------ Persistence ------------
# Structure:
# {
#   "warns": {"guildId:userId": int},
#   "stats": {"guildId": {"warns": int, "timeouts": int}}
# }
store = {"warns": {}, "stats": {}}

def _wkey(gid: int, uid: int) -> str:
    return f"{gid}:{uid}"

def _gstats(gid: int) -> dict:
    g = str(gid)
    if g not in store["stats"]:
        store["stats"][g] = {"warns": 0, "timeouts": 0}
    return store["stats"][g]

def load_data():
    global store
    if DATA_FILE.exists():
        try:
            store = json.loads(DATA_FILE.read_text(encoding="utf-8"))
            if "warns" not in store: store["warns"] = {}
            if "stats" not in store: store["stats"] = {}
        except Exception:
            store = {"warns": {}, "stats": {}}
    else:
        store = {"warns": {}, "stats": {}}

def save_data():
    try:
        DATA_FILE.write_text(json.dumps(store, indent=2), encoding="utf-8")
    except Exception as e:
        print(f"[WARNBOT] Failed to save data: {e}")

def get_warns(gid: int, uid: int) -> int:
    return int(store["warns"].get(_wkey(gid, uid), STARTING_WARNS))

def set_warns(gid: int, uid: int, val: int):
    store["warns"][_wkey(gid, uid)] = int(val)
    save_data()

def reset_warns(gid: int, uid: int):
    set_warns(gid, uid, STARTING_WARNS)

def inc_stat(gid: int, field: str, amount: int = 1):
    gs = _gstats(gid)
    gs[field] = int(gs.get(field, 0)) + amount
    save_data()

def has_bypass(member: discord.Member) -> bool:
    return bool(BYPASS_ROLE_IDS and ({r.id for r in member.roles} & BYPASS_ROLE_IDS))


# --------- Detection (robust) ----------
# Leetspeak/Unicode folding
_LEET = str.maketrans({
    "0": "o", "1": "i", "!": "i", "|": "i", "€": "e",
    "3": "e", "4": "a", "@": "a", "5": "s", "$": "s", "7": "t"
})
def norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s).casefold().translate(_LEET)

# Build regex to match a word even with punctuation/spaces between letters (f.u.c.k, f*u*c*k, f u c k)
def build_word_regex(base: str, allow_suffix=True) -> re.Pattern:
    letters = [re.escape(c) for c in base]
    core = r"[^a-z]*".join(letters)
    suffix = r"(?:s|es|ed|ing|er|ers|y|ies|ass|asses)?" if allow_suffix else ""
    return re.compile(rf"(?<![a-z]){core}{suffix}(?![a-z])")

# Build phrase regex allowing up to 2 filler tokens between words
def build_phrase_regex(phrase: str, fillers: set[str], max_fillers_between=2) -> re.Pattern:
    toks = phrase.split()
    def token_block(t):
        return r"[^a-z]*".join(re.escape(ch) for ch in t)
    filler_alt = "|".join(re.escape(f) for f in sorted(fillers)) if fillers else ""
    between = rf"(?:[^a-z]*(?:{filler_alt})?)"
    between = rf"(?:{between}){{0,{max_fillers_between}}}[^a-z]*"
    core = token_block(toks[0])
    for t in toks[1:]:
        core += between + token_block(t)
    return re.compile(rf"(?<![a-z]){core}(?![a-z])")

WORD_PATS = [build_word_regex(w) for w in INSULT_WORDS]
PHRASE_PATS = [build_phrase_regex(p, PHRASE_FILLERS) for p in INSULT_PHRASES]

def message_has_insult(content: str) -> bool:
    t = norm(content)
    for pat in PHRASE_PATS:
        if pat.search(t):
            return True
    for pat in WORD_PATS:
        if pat.search(t):
            return True
    return False


# ---- Track offending messages to delete on hard action ----
offense_buffer: dict[tuple[int, int], deque] = defaultdict(lambda: deque(maxlen=STARTING_WARNS))


# ================= Events =================
@bot.event
async def on_ready():
    load_data()
    # Sync slash commands globally (first run may take a minute; then cached)
    try:
        synced = await bot.tree.sync()
        print(f"[WARNBOT] Synced {len(synced)} app_commands globally.")
    except Exception as e:
        print(f"[WARNBOT] Slash sync failed: {e}")
    print(f"[WARNBOT] Logged in as {bot.user} (ID: {bot.user.id})")


@bot.event
async def on_message(message: discord.Message):
    # Let slash commands/other listeners work
    await bot.process_commands(message)

    if message.author.bot or not message.guild:
        return
    member = message.author
    if has_bypass(member) or member.guild_permissions.manage_guild:
        return

    if not message_has_insult(message.content):
        return

    gid, uid = message.guild.id, member.id
    key = (gid, uid)

    # Remember this offending message for potential later cleanup
    offense_buffer[key].append(message)

    # Burn a warn
    remaining = max(0, get_warns(gid, uid) - 1)
    set_warns(gid, uid, remaining)
    inc_stat(gid, "warns", 1)

    # --- SOFT WARNING PATH ---
    if remaining > 0:
        text = "You got warned, after another warn, you will get 1 hour timeout"
        reply = None
        try:
            reply = await message.reply(text, mention_author=True)
        except discord.Forbidden:
            try:
                reply = await message.channel.send(f"{member.mention} {text}")
            except Exception:
                pass
        except Exception:
            pass

        async def _del_soft():
            await asyncio.sleep(SOFT_WARN_DELETE_SECONDS)
            if reply:
                try: await reply.delete()
                except Exception: pass
            try: await message.delete()
            except Exception: pass
            # remove from buffer if we deleted it
            try:
                dq = offense_buffer.get(key)
                if dq and message in dq:
                    dq.remove(message)
            except Exception:
                pass
        asyncio.create_task(_del_soft())
        return

    # --- HARD ACTION PATH (0 warns) ---
    moderation_text = (
        "We detected strong violent language against server members, please make sure to follow "
        f"the rules in {RULES_MENTION} if you’re unsure of the rules, you can go to the hashtag rules "
        "and read them again. Please make sure that this problem is not going to be a matter in the future. Thank you."
    )

    # Timeout the user
    try:
        await member.timeout(TIMEOUT_DURATION, reason="Hit 0 warns for violent/insulting language")
        inc_stat(gid, "timeouts", 1)
    except AttributeError:
        try:
            await member.edit(
                communication_disabled_until=discord.utils.utcnow() + TIMEOUT_DURATION,
                reason="Hit 0 warns for violent/insulting language",
            )
            inc_stat(gid, "timeouts", 1)
        except Exception as e:
            print(f"[WARNBOT] Timeout fallback failed for {member}: {e}")
    except discord.Forbidden:
        print("[WARNBOT] Missing permission to timeout members.")
    except Exception as e:
        print(f"[WARNBOT] Unexpected error timing out {member}: {e}")

    # Reply with moderation message
    reply_msg = None
    try:
        reply_msg = await message.reply(moderation_text, mention_author=True)
    except discord.Forbidden:
        try:
            reply_msg = await message.channel.send(f"{member.mention} {moderation_text}")
        except Exception as e:
            print(f"[WARNBOT] Couldn't send moderation message: {e}")
    except Exception as e:
        print(f"[WARNBOT] Couldn't reply: {e}")

    async def delayed_cleanup():
        await asyncio.sleep(HARD_WARN_DELETE_SECONDS)
        if reply_msg:
            try: await reply_msg.delete()
            except Exception: pass
        for msg in list(offense_buffer.get(key, [])):
            try: await msg.delete()
            except Exception: pass
        offense_buffer.pop(key, None)

    asyncio.create_task(delayed_cleanup())
    reset_warns(gid, uid)


# ============== Slash Commands ==============
@bot.tree.command(name="help", description="Show what this bot does and list banned words/phrases.")
async def help_cmd(interaction: discord.Interaction):
    words_preview = ", ".join(sorted(INSULT_WORDS))
    phrases_preview = "; ".join(sorted(INSULT_PHRASES))
    embed = discord.Embed(
        title="No-Insult Bot — Help",
        description=(
            "Hai! I'm **No Insult Bot** 💬\n"
            "I delete insults and warn people.\n"
            f"You have **{STARTING_WARNS} warns** before a **1-hour timeout**."
        ),
        color=discord.Color.orange()
    )
    embed.add_field(name="Banned Words", value=(words_preview or "_none_"), inline=False)
    embed.add_field(name="Banned Phrases", value=(phrases_preview or "_none_"), inline=False)
    embed.set_footer(text="Be nice, drink water, and pet a cat 😌")
    # make it public:
    await interaction.response.send_message(embed=embed, ephemeral=False)

@bot.tree.command(name="stats", description="Show server totals: how many warns and timeouts have happened.")
async def stats_cmd(interaction: discord.Interaction):
    gid = interaction.guild_id
    if gid is None:
        await interaction.response.send_message("This command must be used in a server.", ephemeral=True)
        return
    gs = _gstats(gid)
    embed = discord.Embed(
        title="No-Insult Bot — Stats",
        description="Server-wide moderation totals",
        color=discord.Color.blurple()
    )
    embed.add_field(name="Total Warns", value=str(gs.get("warns", 0)))
    embed.add_field(name="Total Timeouts (1h)", value=str(gs.get("timeouts", 0)))
    # make it public:
    await interaction.response.send_message(embed=embed, ephemeral=False)



# ============== Text Commands (optional) ==============
@bot.command(name="warns")
async def cmd_warns(ctx: commands.Context, member: discord.Member = None):
    member = member or ctx.author
    await ctx.reply(f"👀 {member.mention} has **{get_warns(ctx.guild.id, member.id)}** warnings left.", mention_author=False)

@bot.command(name="setwarns")
@commands.has_permissions(manage_guild=True)
async def cmd_setwarns(ctx: commands.Context, member: discord.Member, value: int):
    value = max(0, value)
    set_warns(ctx.guild.id, member.id, value)
    await ctx.reply(f"🛠️ Set {member.mention}'s warnings to **{value}**.", mention_author=False)

@bot.command(name="resetwarns")
@commands.has_permissions(manage_guild=True)
async def cmd_resetwarns(ctx: commands.Context, member: discord.Member):
    reset_warns(ctx.guild.id, member.id)
    await ctx.reply(f"🔁 Reset {member.mention}'s warnings to **{STARTING_WARNS}**.", mention_author=False)


# ============== Run ==============
if __name__ == "__main__":
    load_data()
    bot.run(TOKEN)