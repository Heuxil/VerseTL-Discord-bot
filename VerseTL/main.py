import discord
from discord.ext import commands, tasks
from discord import app_commands
from dotenv import load_dotenv
import os
import datetime
from keep_alive import keep_alive
import json
import google.auth
from google.oauth2 import service_account
from googleapiclient.discovery import build
import googleapiclient.errors

load_dotenv()
TOKEN = os.getenv("TOKEN")
GUILD_ID = int(os.getenv("GUILD_ID"))

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents)

waitlists = {"na": [], "eu": [], "as": [], "au": []}
MAX_WAITLIST = 20
waitlist_message_ids = {}  # Store message IDs for each region
waitlist_messages = {}  # Store actual message objects for each region
opened_queues = set()
active_testers = {"na": [], "eu": [], "as": [], "au": []}  # Track active testers per region
user_info = {}  # Store user form information {user_id: {"ign": str, "server": str, "region": str}}
last_test_session = datetime.datetime.now()  # Initialize with current time instead of None
last_region_activity = {"na": None, "eu": None, "as": None, "au": None}  # Track last activity per region
tester_stats = {}  # Track test counts for each tester {user_id: test_count}
STATS_FILE = "tester_stats.json"  # File to persist tester statistics
user_test_cooldowns = {}  # Store cooldown timestamps for users {user_id: datetime}

# NEW: Track active testing sessions to prevent duplicates
active_testing_sessions = {}  # {user_id: channel_id}

# Google Sheets configuration
SPREADSHEET_ID = "14JoOjPeQYJ1vq5WW2MGNrtNi79YUTrPw7fwUVVjH0CM"
TIER_COLUMNS = {
    "HT1": "B",
    "LT1": "C",
    "HT2": "D",
    "LT2": "E",
    "HT3": "F",
    "LT3": "G",
    "HT4": "H",
    "LT4": "I",
    "HT5": "J",
    "LT5": "K"
}

def save_tester_stats():
    """Save tester statistics to JSON file"""
    try:
        with open(STATS_FILE, 'w') as f:
            json.dump(tester_stats, f, indent=2)
        print(f"DEBUG: Saved tester stats to {STATS_FILE}")
    except Exception as e:
        print(f"DEBUG: Error saving tester stats: {e}")

def load_tester_stats():
    """Load tester statistics from JSON file"""
    global tester_stats
    try:
        if os.path.exists(STATS_FILE):
            with open(STATS_FILE, 'r') as f:
                loaded_stats = json.load(f)
                # Convert string keys back to integers (JSON keys are always strings)
                tester_stats = {int(user_id): count for user_id, count in loaded_stats.items()}
            print(f"DEBUG: Loaded {len(tester_stats)} tester stats from {STATS_FILE}")
        else:
            print(f"DEBUG: No existing stats file found, starting fresh")
            tester_stats = {}
    except Exception as e:
        print(f"DEBUG: Error loading tester stats: {e}")
        tester_stats = {}

def get_sheets_service():
    """Get Google Sheets service using service account credentials"""
    try:
        # Try to get service account credentials from environment
        creds_json = os.getenv('GOOGLE_SERVICE_ACCOUNT_CREDENTIALS')
        if creds_json:
            creds_info = json.loads(creds_json)
            credentials = service_account.Credentials.from_service_account_info(
                creds_info,
                scopes=['https://www.googleapis.com/auth/spreadsheets']
            )
            return build('sheets', 'v4', credentials=credentials)
    except Exception as e:
        print(f"DEBUG: Error setting up Google Sheets service: {e}")
    return None

async def add_ign_to_sheet(ign: str, tier: str):
    """Add IGN to the appropriate tier column in the Google Sheet"""
    try:
        service = get_sheets_service()
        if not service:
            print("DEBUG: Google Sheets service not available")
            return False

        # Get the column letter for the tier
        column = TIER_COLUMNS.get(tier.upper())
        if not column:
            print(f"DEBUG: Unknown tier: {tier}")
            return False

        # First, get all existing values in the column to find the next empty row
        range_name = f"'VerseTL Crystal'!{column}:{column}"
        result = service.spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID,
            range=range_name
        ).execute()

        values = result.get('values', [])
        next_row = len(values) + 1  # Next empty row

        # Add the IGN to the next empty row in the appropriate column
        range_name = f"'VerseTL Crystal'!{column}{next_row}"
        body = {
            'values': [[ign]]
        }

        service.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range=range_name,
            valueInputOption='RAW',
            body=body
        ).execute()

        print(f"DEBUG: Successfully added {ign} to {tier} column at row {next_row}")
        return True

    except googleapiclient.errors.HttpError as e:
        print(f"DEBUG: Google Sheets API error: {e}")
        return False
    except Exception as e:
        print(f"DEBUG: Error adding IGN to sheet: {e}")
        return False


@bot.tree.command(name="leave", description="Leave all waitlists you're currently in")
async def leave(interaction: discord.Interaction):
    left_regions = []

    for region, queue in waitlists.items():
        if interaction.user.id in queue:
            queue.remove(interaction.user.id)
            left_regions.append(region)

            role = discord.utils.get(interaction.guild.roles,
                                     name=f"Waitlist-{region.upper()}")
            if role and role < interaction.guild.me.top_role:
                try:
                    await interaction.user.remove_roles(role)
                except discord.Forbidden:
                    pass

            await update_waitlist_message(interaction.guild, region)

    if left_regions:
        regions_list = ", ".join(region.upper() for region in left_regions)
        await interaction.response.send_message(f"You left the following waitlists: {regions_list}", ephemeral=True)
    else:
        await interaction.response.send_message("You are not in any waitlist.", ephemeral=True)


@bot.tree.command(name="startqueue", description="Start the queue for testing (Tester role required)")
@app_commands.describe(channel="The waitlist channel to start the queue for")
async def startqueue(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if channel is None:
        channel = interaction.channel

    print(f"DEBUG: /startqueue called by {interaction.user.name} for channel {channel.name}")

    # Check if user has Tester role
    tester_role = discord.utils.get(interaction.user.roles, name="Tester")
    if not tester_role:
        print(f"DEBUG: User {interaction.user.name} doesn't have Tester role")
        await interaction.response.send_message("You must have the Tester role to use this command.", ephemeral=True)
        return

    print(f"DEBUG: User has Tester role, checking channel name: {channel.name}")
    region = get_region_from_channel(channel.name)
    print(f"DEBUG: Detected region: {region}")

    if not region:
        await interaction.response.send_message(f"This is not a valid waitlist channel. Channel name: {channel.name}", ephemeral=True)
        return

    opened_queues.add(region)

    # Update the last activity time for this region
    last_region_activity[region] = datetime.datetime.now()

    # Add the tester to active testers if not already there
    if interaction.user.id not in active_testers[region]:
        active_testers[region].append(interaction.user.id)

    print(f"DEBUG: Added {region} to opened_queues: {opened_queues}")
    print(f"DEBUG: Active testers for {region}: {active_testers[region]}")

    waitlist_channel = discord.utils.get(interaction.guild.text_channels, name=f"waitlist-{region}")

    # Send response first to avoid interaction error
    await interaction.response.send_message(f"{region.upper()} waitlist is now active in {waitlist_channel.mention}. You are now an active tester.", ephemeral=True)

    # Then update the existing message (no purge, so it will update instead of recreating)
    await update_waitlist_message(interaction.guild, region)


@bot.tree.command(name="stopqueue", description="Remove yourself from active testers (Tester role required)")
@app_commands.describe(channel="The waitlist channel to leave as tester")
async def stopqueue(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if channel is None:
        channel = interaction.channel

    # Check if user has Tester role
    tester_role = discord.utils.get(interaction.user.roles, name="Tester")
    if not tester_role:
        await interaction.response.send_message("You must have the Tester role to use this command.", ephemeral=True)
        return

    region = get_region_from_channel(channel.name)
    if not region:
        await interaction.response.send_message("This is not a valid waitlist channel.", ephemeral=True)
        return

    # Remove only this tester from active testers
    if interaction.user.id in active_testers[region]:
        active_testers[region].remove(interaction.user.id)

        # If no more active testers, remove the region from opened queues
        if not active_testers[region]:
            opened_queues.discard(region)
            waitlists[region] = []  # Clear waitlist when no testers left

        await update_waitlist_message(interaction.guild, region)
        await interaction.response.send_message(f"You have been removed from active testers for {region.upper()} in {channel.mention}.", ephemeral=True)
    else:
        await interaction.response.send_message(f"You are not an active tester for {region.upper()}.", ephemeral=True)


@bot.tree.command(name="nextuser", description="Create a private channel for the next person in waitlist (Tester role required)")
@app_commands.describe(channel="The waitlist channel to get the next person from")
async def nextuser(interaction: discord.Interaction, channel: discord.TextChannel = None):
    if channel is None:
        channel = interaction.channel

    # Check if user has Tester role
    tester_role = discord.utils.get(interaction.user.roles, name="Tester")
    if not tester_role:
        await interaction.response.send_message("You must have the Tester role to use this command.", ephemeral=True)
        return

    region = get_region_from_channel(channel.name)
    if not region:
        await interaction.response.send_message("This is not a valid waitlist channel.", ephemeral=True)
        return

    # Check if there's someone in the waitlist
    if not waitlists[region]:
        await interaction.response.send_message(f"No one is in the {region.upper()} waitlist.", ephemeral=True)
        return

    # Get the next person in line
    next_user_id = waitlists[region].pop(0)
    next_user = interaction.guild.get_member(next_user_id)

    if not next_user:
        await interaction.response.send_message("Could not find the next user in the waitlist.", ephemeral=True)
        return

    # FIXED: Check if user already has an active testing session
    if next_user_id in active_testing_sessions:
        existing_channel_id = active_testing_sessions[next_user_id]
        existing_channel = interaction.guild.get_channel(existing_channel_id)

        if existing_channel:
            await interaction.response.send_message(
                f"{next_user.mention} already has an active testing session in {existing_channel.mention}.", 
                ephemeral=True
            )
            return
        else:
            # Channel was deleted but still tracked, clean it up
            del active_testing_sessions[next_user_id]

    # Find the appropriate category based on region
    category_name = f"Eval {region.upper()}"
    category = discord.utils.get(interaction.guild.categories, name=category_name)

    if not category:
        await interaction.response.send_message(f"Could not find category {category_name}.", ephemeral=True)
        return

    # FIXED: Create unique channel name to avoid conflicts
    timestamp = int(datetime.datetime.now().timestamp())
    channel_name = f"eval-{next_user.display_name.lower().replace(' ', '-')}-{timestamp}"

    # Set permissions for the private channel
    overwrites = {
        interaction.guild.default_role: discord.PermissionOverwrite(read_messages=False),
        next_user: discord.PermissionOverwrite(read_messages=True, send_messages=True)
    }

    # Give access to all users with Tester role
    tester_role = discord.utils.get(interaction.guild.roles, name="Tester")
    if tester_role:
        overwrites[tester_role] = discord.PermissionOverwrite(read_messages=True, send_messages=True)

    try:
        # Create the channel
        new_channel = await interaction.guild.create_text_channel(
            name=channel_name,
            category=category,
            overwrites=overwrites
        )

        # FIXED: Track the active testing session
        active_testing_sessions[next_user_id] = new_channel.id

        # Remove waitlist/matchmaking roles
        roles_to_remove = []
        possible_role_names = [
            f"Waitlist-{region.upper()}",
            f"{region.upper()} Waitlist",
            f"{region.upper()} Matchmaking",
            f"waitlist-{region.upper()}",
            f"waitlist-{region.lower()}",
            f"{region.lower()} waitlist",
            f"{region.lower()} matchmaking"
        ]

        for role_name in possible_role_names:
            role = discord.utils.get(interaction.guild.roles, name=role_name)
            if role and role in next_user.roles and role < interaction.guild.me.top_role:
                roles_to_remove.append(role)

        for role in roles_to_remove:
            try:
                await next_user.remove_roles(role)
                print(f"DEBUG: Successfully removed role '{role.name}' from {next_user.name}")
            except discord.Forbidden:
                print(f"DEBUG: No permission to remove role '{role.name}' from {next_user.name}")
            except Exception as e:
                print(f"DEBUG: Error removing role '{role.name}': {e}")

        # Update waitlist message
        await update_waitlist_message(interaction.guild, region)

        # Send confirmation to the tester
        await interaction.response.send_message(f"Created private channel {new_channel.mention} for {next_user.mention}.", ephemeral=True)

        # Activate 4-day cooldown for the user
        cooldown_end = datetime.datetime.now() + datetime.timedelta(days=4)
        user_test_cooldowns[next_user_id] = cooldown_end
        print(f"DEBUG: Set 4-day cooldown for user {next_user.name} (ID: {next_user_id}) until {cooldown_end}")

        # Send user info embed in the new channel
        user_data = user_info.get(next_user_id, {})

        if user_data:
            info_embed = discord.Embed(
                title="Welcome to your Evaluation Session",
                description=f"Hello {next_user.mention}! You have been selected for testing in the {region.upper()} region.\n\nYour tester {interaction.user.mention} will guide you through the process.\n\n**IGN:** {user_data.get('ign', 'N/A')}\n**Preferred Server:** {user_data.get('server', 'N/A')}",
                color=0x00ff7f
            )
            await new_channel.send(embed=info_embed)
        else:
            info_embed = discord.Embed(
                title="Welcome to your Evaluation Session",
                description=f"Hello {next_user.mention}! You have been selected for testing in the {region.upper()} region.\n\nYour tester {interaction.user.mention} will guide you through the process.\n\n**IGN:** N/A\n**Preferred Server:** N/A",
                color=0x00ff7f
            )
            await new_channel.send(embed=info_embed)

    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to create channels in that category.", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"An error occurred while creating the channel: {str(e)}", ephemeral=True)


@bot.tree.command(name="passeval", description="Transfer eval channel to High Eval category (Tester role required)")
async def passeval(interaction: discord.Interaction):
    # Check if user has Tester role
    tester_role = discord.utils.get(interaction.user.roles, name="Tester")
    if not tester_role:
        await interaction.response.send_message("You must have the Tester role to use this command.", ephemeral=True)
        return

    # Check if this is an eval channel (starts with "eval-")
    if not interaction.channel.name.startswith("eval-"):
        await interaction.response.send_message("This command can only be used in eval channels.", ephemeral=True)
        return

    # Determine region from current category
    current_category = interaction.channel.category
    if not current_category:
        await interaction.response.send_message("Channel must be in a category to determine region.", ephemeral=True)
        return

    # Extract region from category name (e.g., "Eval NA" -> "na")
    category_name = current_category.name.lower()
    region = None
    for r in ["na", "eu", "as", "au"]:
        if r in category_name:
            region = r
            break

    if not region:
        await interaction.response.send_message("Could not determine region from current category.", ephemeral=True)
        return

    # Find the High Eval category for this region
    high_eval_category_name = f"High Eval {region.upper()}"
    high_eval_category = discord.utils.get(interaction.guild.categories, name=high_eval_category_name)

    if not high_eval_category:
        await interaction.response.send_message(f"Could not find {high_eval_category_name} category.", ephemeral=True)
        return

    try:
        # Move the channel to High Eval category
        await interaction.channel.edit(category=high_eval_category)

        # Send confirmation message
        await interaction.response.send_message(f"✅ This channel has been transferred to {high_eval_category_name}.", ephemeral=True)

        # Send notification in the channel
        embed = discord.Embed(
            title="🔥 High Evaluation",
            description=f"This evaluation has been transferred to **{high_eval_category_name}** by {interaction.user.mention}.",
            color=0xff6600  # Orange color
        )
        await interaction.followup.send(embed=embed)

    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to move this channel.", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"An error occurred while moving the channel: {str(e)}", ephemeral=True)


@bot.tree.command(name="close", description="Close an eval channel (Tester role required)")
async def close(interaction: discord.Interaction):
    # Check if user has Tester role
    tester_role = discord.utils.get(interaction.user.roles, name="Tester")
    if not tester_role:
        await interaction.response.send_message("You must have the Tester role to use this command.", ephemeral=True)
        return

    # Check if this is an eval channel (starts with "eval-")
    if not interaction.channel.name.startswith("eval-"):
        await interaction.response.send_message("This command can only be used in eval channels.", ephemeral=True)
        return

    try:
        # FIXED: Clean up active testing session when closing channel
        channel_id = interaction.channel.id
        user_to_remove = None
        for user_id, active_channel_id in active_testing_sessions.items():
            if active_channel_id == channel_id:
                user_to_remove = user_id
                break

        if user_to_remove:
            del active_testing_sessions[user_to_remove]
            print(f"DEBUG: Removed active testing session for user {user_to_remove}")

        # Send confirmation message before deleting
        embed = discord.Embed(
            title="🔒 Channel Closing",
            description=f"This evaluation channel is being closed by {interaction.user.mention}.\n\nChannel will be deleted in 5 seconds...",
            color=0xff0000  # Red color
        )

        await interaction.response.send_message(embed=embed)

        # Wait 5 seconds then delete the channel
        import asyncio
        await asyncio.sleep(5)
        await interaction.channel.delete(reason=f"Eval channel closed by {interaction.user.name}")

    except discord.Forbidden:
        await interaction.response.send_message("I don't have permission to delete this channel.", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"An error occurred while closing the channel: {str(e)}", ephemeral=True)


@bot.tree.command(name="results", description="Post tier test results")
@app_commands.describe(
    user="The user who took the test",
    ign="Minecraft IGN of the player",
    region="Region where the test was taken",
    gamemode="Game mode tested",
    current_rank="Current rank before the test",
    earned_rank="Rank earned from the test"
)
@app_commands.choices(
    region=[
        app_commands.Choice(name="NA", value="NA"),
        app_commands.Choice(name="EU", value="EU"),
        app_commands.Choice(name="AS", value="AS"),
        app_commands.Choice(name="AU", value="AU")
    ],
    gamemode=[
        app_commands.Choice(name="Crystal", value="Crystal")
    ],
    current_rank=[
        app_commands.Choice(name="N/A", value="N/A"),
        app_commands.Choice(name="HT1", value="HT1"),
        app_commands.Choice(name="LT1", value="LT1"),
        app_commands.Choice(name="HT2", value="HT2"),
        app_commands.Choice(name="LT2", value="LT2"),
        app_commands.Choice(name="HT3", value="HT3"),
        app_commands.Choice(name="LT3", value="LT3"),
        app_commands.Choice(name="HT4", value="HT4"),
        app_commands.Choice(name="LT4", value="LT4"),
        app_commands.Choice(name="HT5", value="HT5"),
        app_commands.Choice(name="LT5", value="LT5")
    ],
    earned_rank=[
        app_commands.Choice(name="HT1", value="HT1"),
        app_commands.Choice(name="LT1", value="LT1"),
        app_commands.Choice(name="HT2", value="HT2"),
        app_commands.Choice(name="LT2", value="LT2"),
        app_commands.Choice(name="HT3", value="HT3"),
        app_commands.Choice(name="LT3", value="LT3"),
        app_commands.Choice(name="HT4", value="HT4"),
        app_commands.Choice(name="LT4", value="LT4"),
        app_commands.Choice(name="HT5", value="HT5"),
        app_commands.Choice(name="LT5", value="LT5")
    ]
)
async def results(interaction: discord.Interaction, user: discord.Member, ign: str, region: str, gamemode: str, current_rank: str, earned_rank: str):
    # Check if user has Tester role
    tester_role = discord.utils.get(interaction.user.roles, name="Tester")
    if not tester_role:
        await interaction.response.send_message("You must have the Tester role to use this command.", ephemeral=True)
        return

    # FIXED: Check if this is an eval channel to prevent duplicate results
    if not interaction.channel.name.startswith("eval-"):
        await interaction.response.send_message("This command can only be used in eval channels to prevent duplicate results.", ephemeral=True)
        return

    # Find the results channel
    results_channel = discord.utils.get(interaction.guild.text_channels, name="🏆┃results")
    if not results_channel:
        await interaction.response.send_message("Results channel not found.", ephemeral=True)
        return

    # FIXED: Check for duplicate results for this user in recent messages
    duplicate_found = False
    async for message in results_channel.history(limit=50):  # Check last 50 messages
        if message.embeds and message.embeds[0].title:
            if f"{ign}'s Test Results" in message.embeds[0].title:
                # Check if it's a recent duplicate (within last hour)
                time_diff = datetime.datetime.now(datetime.timezone.utc) - message.created_at
                if time_diff.total_seconds() < 3600:  # 1 hour in seconds
                    duplicate_found = True
                    break

    if duplicate_found:
        await interaction.response.send_message(f"⚠️ A result for {ign} was already posted recently. Please check {results_channel.mention} to avoid duplicates.", ephemeral=True)
        return

    # Create the embed similar to the image
    embed = discord.Embed(
        title=f"{ign}'s Test Results",
        color=0xff0000  # Red color for the left border
    )

    # Format the description like in the image
    description = (
        f"**Tester:**\n{interaction.user.mention}\n"
        f"**Region:**\n{region}\n"
        f"**Minecraft IGN:**\n{ign}\n"
        f"**Previous Tier:**\n{current_rank}\n"
        f"**Tier Earned:**\n{earned_rank}"
    )

    embed.description = description

    # Add Minecraft head as thumbnail using the IGN
    minecraft_head_url = f"https://mc-heads.net/head/{ign}/100"
    embed.set_thumbnail(url=minecraft_head_url)

    # Send the embed to results channel
    sent_message = await results_channel.send(embed=embed)

    # Add automatic emoji reactions
    emojis = ["👑", "🤯", "💀", "😱", "🔥"]

    try:
        for emoji in emojis:
            await sent_message.add_reaction(emoji)
    except discord.Forbidden:
        print("Bot doesn't have permission to add reactions")
    except Exception as e:
        print(f"Error adding reactions: {e}")

    # Update tester stats
    tester_id = interaction.user.id
    if tester_id not in tester_stats:
        tester_stats[tester_id] = 0
    tester_stats[tester_id] += 1

    # Save stats to file immediately after updating
    save_tester_stats()

    # Add IGN to Google Sheet in the appropriate tier column
    sheet_success = await add_ign_to_sheet(ign, earned_rank)

    # Update leaderboard
    await update_leaderboard(interaction.guild)

    # FIXED: Clean up active testing session after results are posted
    user_id = user.id
    if user_id in active_testing_sessions:
        del active_testing_sessions[user_id]
        print(f"DEBUG: Removed active testing session for user {user_id} after results posted")

    # NEW: Give the user the role corresponding to their earned rank
    role_given = False
    earned_role = discord.utils.get(interaction.guild.roles, name=earned_rank)

    if earned_role and earned_role < interaction.guild.me.top_role:
        try:
            # Remove any existing tier roles first to avoid conflicts
            tier_roles = ["HT1", "LT1", "HT2", "LT2", "HT3", "LT3", "HT4", "LT4", "HT5", "LT5"]
            roles_to_remove = []

            for tier_role_name in tier_roles:
                existing_tier_role = discord.utils.get(interaction.guild.roles, name=tier_role_name)
                if existing_tier_role and existing_tier_role in user.roles:
                    roles_to_remove.append(existing_tier_role)

            # Remove old tier roles
            if roles_to_remove:
                await user.remove_roles(*roles_to_remove, reason=f"Removing old tier roles before giving {earned_rank}")
                print(f"DEBUG: Removed old tier roles {[role.name for role in roles_to_remove]} from {user.name}")

            # Add the new earned role
            await user.add_roles(earned_role, reason=f"Earned {earned_rank} from tier test")
            role_given = True
            print(f"DEBUG: Successfully gave {earned_rank} role to {user.name}")

        except discord.Forbidden:
            print(f"DEBUG: No permission to manage roles for {user.name}")
        except Exception as e:
            print(f"DEBUG: Error managing roles for {user.name}: {e}")
    else:
        print(f"DEBUG: Role {earned_rank} not found or bot doesn't have sufficient permissions")

    # Confirm to the tester with Sheet and Role status
    confirmation_parts = [f"✅ Results posted for {user.mention} in {results_channel.mention}"]

    if sheet_success:
        confirmation_parts.append(f"✅ IGN added to {earned_rank} tier in spreadsheet")
    else:
        confirmation_parts.append("⚠️ Could not add IGN to spreadsheet (check configuration)")

    if role_given:
        confirmation_parts.append(f"✅ {earned_rank} role given to {user.mention}")
    else:
        confirmation_parts.append(f"⚠️ Could not give {earned_rank} role (check permissions/role exists)")

    confirmation_parts.append("✅ Testing session completed")

    await interaction.response.send_message("\n".join(confirmation_parts), ephemeral=True)


class WaitlistModal(discord.ui.Modal):

    def __init__(self):
        super().__init__(title="Enter Waitlist - VerseTL")

        self.minecraft_ign = discord.ui.TextInput(
            label="Enter Your Minecraft IGN",
            placeholder="heuxil",
            required=True,
            max_length=16)

        self.minecraft_server = discord.ui.TextInput(
            label="Preferred Minecraft Server (Must Be Known)",
            placeholder="Enter server name",
            required=True,
            max_length=100)

        self.region = discord.ui.TextInput(label="Region (NA/EU/AS/AU)",
                                           placeholder="NA",
                                           required=True,
                                           max_length=2)

        self.add_item(self.minecraft_ign)
        self.add_item(self.minecraft_server)
        self.add_item(self.region)

    async def on_submit(self, interaction: discord.Interaction):
        # Check if user is on cooldown (4 days)
        user_id = interaction.user.id
        if user_id in user_test_cooldowns:
            cooldown_time = user_test_cooldowns[user_id]
            current_time = datetime.datetime.now()
            time_remaining = cooldown_time - current_time

            if time_remaining.total_seconds() > 0:
                days = time_remaining.days
                hours = time_remaining.seconds // 3600
                minutes = (time_remaining.seconds % 3600) // 60

                cooldown_embed = discord.Embed(
                    title="⏰ Cooldown Active",
                    description=f"You must wait **{days} days, {hours} hours, and {minutes} minutes** before you can request another test.",
                    color=0xff0000
                )
                cooldown_embed.set_footer(text="Cooldown expires after 4 days from your last test channel creation")

                await interaction.response.send_message(embed=cooldown_embed, ephemeral=True)
                return

        # FIXED: Check if user already has an active testing session
        if user_id in active_testing_sessions:
            existing_channel_id = active_testing_sessions[user_id]
            existing_channel = interaction.guild.get_channel(existing_channel_id)

            if existing_channel:
                await interaction.response.send_message(
                    f"⚠️ You already have an active testing session in {existing_channel.mention}. Please complete that test first.",
                    ephemeral=True
                )
                return
            else:
                # Channel was deleted but still tracked, clean it up
                del active_testing_sessions[user_id]

        region_input = self.region.value.lower().strip()

        # Validate region
        valid_regions = ["na", "eu", "as", "au"]
        if region_input not in valid_regions:
            await interaction.response.send_message(
                "Invalid region. Please use NA, EU, AS, or AU.",
                ephemeral=True)
            return

        # Check if user is already in any waitlist
        user_regions = []
        for region, queue in waitlists.items():
            if interaction.user.id in queue:
                user_regions.append(region)

        if user_regions:
            if len(user_regions) == 1:
                existing_region = user_regions[0]
                await interaction.response.send_message(
                    f"You're already in a waitlist. Visit <#waitlist-{existing_region}> to see your position.",
                    ephemeral=True)
            else:
                regions_channels = ", ".join([f"<#waitlist-{region}>" for region in user_regions])
                await interaction.response.send_message(
                    f"You're already in multiple waitlists: {regions_channels}",
                    ephemeral=True)
            return

        # Check if waitlist is full
        if len(waitlists[region_input]) >= MAX_WAITLIST:
            await interaction.response.send_message(
                f"The {region_input.upper()} waitlist is full.",
                ephemeral=True)
            return

        # Store user information
        user_info[interaction.user.id] = {
            "ign": self.minecraft_ign.value,
            "server": self.minecraft_server.value,
            "region": region_input.upper()
        }

        # Add user to waitlist
        waitlists[region_input].append(interaction.user.id)

        # Give waitlist role (with permission check)
        waitlist_role = discord.utils.get(
            interaction.guild.roles,
            name=f"Waitlist-{region_input.upper()}")
        if waitlist_role and waitlist_role < interaction.guild.me.top_role:
            try:
                await interaction.user.add_roles(waitlist_role)
            except discord.Forbidden:
                pass

        # Give matchmaking role (with permission check)
        matchmaking_role = discord.utils.get(
            interaction.guild.roles,
            name=f"{region_input.upper()} Matchmaking")
        if matchmaking_role and matchmaking_role < interaction.guild.me.top_role:
            try:
                await interaction.user.add_roles(matchmaking_role)
            except discord.Forbidden:
                pass

        # Update waitlist message
        await update_waitlist_message(interaction.guild, region_input)

        # Send confirmation message
        embed = discord.Embed(
            description=f"You have entered the waitlist. Visit <#waitlist-{region_input}> to enter queue.",
            color=discord.Color.from_rgb(47, 49, 54))
        embed.set_footer(text="Only you can see this • Dismiss message")

        await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.event
async def on_interaction(interaction: discord.Interaction):
    print(
        f"DEBUG: Interaction received - Type: {interaction.type}, Data: {getattr(interaction, 'data', 'No data')}"
    )

    if interaction.type == discord.InteractionType.component:
        custom_id = interaction.data["custom_id"]

        # Handle Enter Waitlist button from request-test channel
        if custom_id == "open_form":
            # Check if this is from the request-test channel
            if interaction.channel.name == "📨┃request-test":
                modal = WaitlistModal()
                await interaction.response.send_modal(modal)
                return

            # Handle Join Queue button from waitlist channels
            for region in waitlists:
                if interaction.channel.name.lower() == f"waitlist-{region}":
                    # FIXED: Check if user already has an active testing session
                    user_id = interaction.user.id
                    if user_id in active_testing_sessions:
                        existing_channel_id = active_testing_sessions[user_id]
                        existing_channel = interaction.guild.get_channel(existing_channel_id)

                        if existing_channel:
                            await interaction.response.send_message(
                                f"⚠️ You already have an active testing session in {existing_channel.mention}. Please complete that test first.",
                                ephemeral=True
                            )
                            return
                        else:
                            # Channel was deleted but still tracked, clean it up
                            del active_testing_sessions[user_id]

                    if interaction.user.id in waitlists[region]:
                        await interaction.response.send_message(
                            "You're already in the queue.", ephemeral=True)
                        return
                    if len(waitlists[region]) >= MAX_WAITLIST:
                        await interaction.response.send_message(
                            "Queue is full.", ephemeral=True)
                        return

                    waitlists[region].append(interaction.user.id)
                    role = discord.utils.get(interaction.guild.roles,
                                             name=f"Waitlist-{region.upper()}")
                    if role and role < interaction.guild.me.top_role:
                        try:
                            await interaction.user.add_roles(role)
                        except discord.Forbidden:
                            pass
                    await interaction.response.send_message(
                        f"Added to {region.upper()} queue.",
                        ephemeral=True)
                    await update_waitlist_message(interaction.guild, region)
                    return
            await interaction.response.send_message(
                "Invalid waitlist region.", ephemeral=True)


@tasks.loop(minutes=1)
async def refresh_messages():
    global last_test_session
    # Update timestamp every minute
    last_test_session = datetime.datetime.now()

    print("DEBUG: Starting periodic refresh of waitlist messages")
    for guild in bot.guilds:
        for region in waitlists.keys():
            try:
                await update_waitlist_message(guild, region)
                print(f"DEBUG: Successfully refreshed waitlist message for {region}")
            except Exception as e:
                print(f"DEBUG: Error refreshing waitlist message for {region}: {e}")


async def update_waitlist_message(guild: discord.Guild, region: str):
    global last_test_session

    channel = discord.utils.get(guild.text_channels, name=f"waitlist-{region}")
    if not channel:
        print(f"DEBUG: Channel waitlist-{region} not found")
        return

    # CORRECTION: Seulement afficher les testeurs qui ont fait /startqueue ET qui sont en ligne
    tester_ids = []
    # On vérifie d'abord si la queue est ouverte ET s'il y a des testeurs actifs
    if region in opened_queues:
        for tester_id in active_testers[region]:
            member = guild.get_member(tester_id)
            if member and member.status != discord.Status.offline:
                tester_ids.append(tester_id)

    queue_display = "\n".join(
        [f"{i+1}. <@{uid}>"
         for i, uid in enumerate(waitlists[region])]) or "*No one in queue*"
    testers_display = "\n".join(
        [f"{i+1}. <@{uid}>"
         for i, uid in enumerate(tester_ids)]) or "*No testers online*"

    # Use region-specific timestamp
    region_last_active = last_region_activity.get(region)
    timestamp = region_last_active.strftime(
        "%B %d, %Y %I:%M %p") if region_last_active else "Never"

    # Check if queue is opened and has testers
    if region in opened_queues and tester_ids:
        color = discord.Color.from_rgb(220, 80, 120)  # More red-tinted pink
        description = (
            f"**Tester(s) Available!**\n\n"
            f"Use /leave if you wish to be removed from the waitlist or queue.\n"
            f"**Queue**\n{queue_display}\n\n"
            f"**Testers**\n{testers_display}")
        show_button = True
        ping_content = "@here"
    else:
        # Queue is not opened OR no testers available
        color = discord.Color.red()
        description = (
            "**No Testers Online**\n\n"
            f"No testers for your region are available at this time.\n"
            f"You will be pinged when a tester is available.\n"
            f"Check back later!\n\n"
            f"**Last testing session:** {timestamp}")
        show_button = False
        ping_content = None

    embed = discord.Embed(description=description, color=color)

    view = discord.ui.View()
    if show_button:
        view.add_item(
            discord.ui.Button(label="Join Queue",
                              style=discord.ButtonStyle.primary,
                              custom_id="open_form"))

    # FIXED: Improved message management to prevent duplicates
    try:
        # Check if we have a stored message object that's still valid
        if region in waitlist_messages:
            try:
                stored_message = waitlist_messages[region]
                # Try to edit the stored message object directly
                await stored_message.edit(content=ping_content, embed=embed, view=view)
                print(f"DEBUG: Successfully edited stored message object for {region}")
                return
            except (discord.NotFound, discord.HTTPException) as e:
                print(f"DEBUG: Stored message object invalid for {region}: {e}")
                # Remove the invalid stored message
                del waitlist_messages[region]
                if region in waitlist_message_ids:
                    del waitlist_message_ids[region]

        # If we have a message ID but no stored object, try to fetch and store it
        if region in waitlist_message_ids:
            try:
                message_id = waitlist_message_ids[region]
                fetched_message = await channel.fetch_message(message_id)
                waitlist_messages[region] = fetched_message  # Store the message object
                await fetched_message.edit(content=ping_content, embed=embed, view=view)
                print(f"DEBUG: Successfully fetched and edited message {message_id} for {region}")
                return
            except discord.NotFound:
                print(f"DEBUG: Message ID {waitlist_message_ids[region]} not found for {region}")
                del waitlist_message_ids[region]
            except Exception as e:
                print(f"DEBUG: Error fetching message for {region}: {e}")
                if region in waitlist_message_ids:
                    del waitlist_message_ids[region]

        # If we get here, we need to find or create a message
        # Look for existing bot messages in the channel (limited to recent messages)
        existing_message = None
        async for message in channel.history(limit=10):  # Reduced limit to prevent conflicts
            if message.author == bot.user and message.embeds:
                existing_message = message
                break

        if existing_message:
            # Found an existing bot message, store and edit it
            waitlist_messages[region] = existing_message
            waitlist_message_ids[region] = existing_message.id
            await existing_message.edit(content=ping_content, embed=embed, view=view)
            print(f"DEBUG: Found and edited existing message {existing_message.id} for {region}")

            # Clean up other bot messages in the channel
            message_count = 0
            async for message in channel.history(limit=20):
                if message.author == bot.user and message.id != existing_message.id:
                    try:
                        await message.delete()
                        message_count += 1
                        if message_count >= 3:  # Limit cleanup to avoid rate limits
                            break
                    except:
                        pass
        else:
            # No existing message found, create a new one (this should be rare)
            new_message = await channel.send(content=ping_content, embed=embed, view=view)
            waitlist_messages[region] = new_message
            waitlist_message_ids[region] = new_message.id
            print(f"DEBUG: Created new message {new_message.id} for {region}")

    except Exception as e:
        print(f"DEBUG: Error in update_waitlist_message for {region}: {e}")


def get_region_from_channel(channel_name: str):
    print(f"DEBUG: get_region_from_channel called with: {channel_name}")
    channel_lower = channel_name.lower()

    # Check for exact matches ONLY
    for key in waitlists:
        expected_name = f"waitlist-{key}"
        print(f"DEBUG: Comparing '{channel_lower}' with '{expected_name}'")
        if channel_lower == expected_name:
            print(f"DEBUG: Found exact match for region: {key}")
            return key

    print(f"DEBUG: No region found for channel: {channel_name}")
    return None


async def update_leaderboard(guild: discord.Guild):
    """Update the tester leaderboard in the testing-leaderboard channel"""
    leaderboard_channel = discord.utils.get(guild.text_channels, name="🏅┃testing-leaderboard")
    if not leaderboard_channel:
        print("DEBUG: Leaderboard channel not found")
        return

    # Sort testers by test count (descending) and take top 10
    sorted_testers = sorted(tester_stats.items(), key=lambda x: x[1], reverse=True)[:10]

    # Create leaderboard embed
    embed = discord.Embed(
        color=0x2f3136  # Dark gray color to match Discord's dark theme
    )

    # Add title as description with custom formatting
    embed.description = "## 🏆 **Top Testers Leaderboard**\n*Ranking of the most active testers*"

    if not sorted_testers:
        embed.add_field(
            name="",
            value="```\n📊 RANKING\n\n⚠️  No tests performed yet\n```",
            inline=False
        )
    else:
        # Create the leaderboard text with formatting
        leaderboard_text = "```\n📊 RANKING\n\n"

        for i, (tester_id, test_count) in enumerate(sorted_testers):
            member = guild.get_member(tester_id)
            if member:
                # Format rank with proper spacing
                rank_display = f"{i+1:2d}."
                username = member.display_name[:20]  # Limit username length
                tests_display = f"{test_count} test{'s' if test_count > 1 else ''}"

                leaderboard_text += f"{rank_display} {username:<20} {tests_display}\n"

        leaderboard_text += "```"

        embed.add_field(
            name="",
            value=leaderboard_text,
            inline=False
        )

    # Add footer with last update time
    embed.set_footer(
        text=f"Last updated: {datetime.datetime.now().strftime('%m/%d/%Y at %H:%M')}",
        icon_url="https://cdn.discordapp.com/emojis/1234567890123456789.png"  # Optional: add a small icon
    )

    try:
        # FIXED: Better leaderboard message management
        existing_message = None
        async for message in leaderboard_channel.history(limit=10):
            if message.author == guild.me and message.embeds:
                if "Top Testers Leaderboard" in str(message.embeds[0].description):
                    existing_message = message
                    break

        if existing_message:
            await existing_message.edit(embed=embed)
            print("DEBUG: Updated existing leaderboard message")

            # Clean up any duplicate leaderboard messages
            message_count = 0
            async for message in leaderboard_channel.history(limit=20):
                if (message.author == guild.me and message.embeds and 
                    message.id != existing_message.id and 
                    "Top Testers Leaderboard" in str(message.embeds[0].description)):
                    try:
                        await message.delete()
                        message_count += 1
                        if message_count >= 3:
                            break
                    except:
                        pass
        else:
            # Create new leaderboard message
            await leaderboard_channel.send(embed=embed)
            print("DEBUG: Created new leaderboard message")

    except Exception as e:
        print(f"DEBUG: Error updating leaderboard: {e}")


async def create_initial_waitlist_message(guild: discord.Guild, region: str):
    """Create the initial waitlist message and store references to it"""
    channel = discord.utils.get(guild.text_channels, name=f"waitlist-{region}")
    if not channel:
        return

    # Create the initial embed content with region-specific timestamp
    region_last_active = last_region_activity.get(region)
    timestamp = region_last_active.strftime("%B %d, %Y %I:%M %p") if region_last_active else "Never"

    embed = discord.Embed(
        description=(
            "**No Testers Online**\n\n"
            f"No testers for your region are available at this time.\n"
            f"You will be pinged when a tester is available.\n"
            f"Check back later!\n\n"
            f"**Last testing session:** {timestamp}"
        ),
        color=discord.Color.red()
    )

    # Create the initial message
    try:
        initial_message = await channel.send(embed=embed)

        # Store both the message object and ID
        waitlist_messages[region] = initial_message
        waitlist_message_ids[region] = initial_message.id

        print(f"DEBUG: Created and stored initial message {initial_message.id} for {region}")

    except Exception as e:
        print(f"DEBUG: Error creating initial message for {region}: {e}")


# FIXED: Add cleanup function for deleted channels
@bot.event
async def on_guild_channel_delete(channel):
    """Clean up tracking when eval channels are deleted"""
    if channel.name.startswith("eval-"):
        # Remove from active testing sessions if it exists
        channel_id = channel.id
        user_to_remove = None

        for user_id, active_channel_id in active_testing_sessions.items():
            if active_channel_id == channel_id:
                user_to_remove = user_id
                break

        if user_to_remove:
            del active_testing_sessions[user_to_remove]
            print(f"DEBUG: Cleaned up active testing session for user {user_to_remove} (channel deleted)")


@bot.event
async def on_ready():
    print(f"{bot.user.name} is ready.")
    print(f"DEBUG: Bot is in {len(bot.guilds)} guild(s)")

    # Load tester statistics from file
    load_tester_stats()

    # Reset all queues and testers on startup to ensure "No tester online" state
    global opened_queues, active_testers, waitlists, waitlist_message_ids, waitlist_messages, active_testing_sessions
    opened_queues.clear()
    for region in active_testers:
        active_testers[region].clear()
    # Also clear all waitlists on startup
    for region in waitlists:
        waitlists[region].clear()
    # Clear message IDs and objects to prevent conflicts
    waitlist_message_ids.clear()
    waitlist_messages.clear()
    # FIXED: Clear active testing sessions on startup
    active_testing_sessions.clear()
    print("DEBUG: Cleared all opened queues, active testers, waitlists, message references, and active testing sessions on startup")

    # Sync slash commands
    try:
        # Sync globalement
        synced = await bot.tree.sync()
        print(f"DEBUG: Synced {len(synced)} slash command(s) globally")

        # Sync spécifiquement pour ce serveur si GUILD_ID est défini
        if GUILD_ID:
            guild = discord.Object(id=GUILD_ID)
            synced_guild = await bot.tree.sync(guild=guild)
            print(f"DEBUG: Synced {len(synced_guild)} slash command(s) for guild {GUILD_ID}")
    except Exception as e:
        print(f"DEBUG: Failed to sync commands: {e}")

    # Bot commands loaded
    print(f"DEBUG: Loaded {len(bot.commands)} commands")
    for command in bot.commands:
        print(f"DEBUG: Command loaded: {command.name}")

    for guild in bot.guilds:
        # FIXED: Clean up request channel to prevent duplicate buttons
        request_channel = discord.utils.get(guild.text_channels,
                                            name="📨┃request-test")
        if request_channel:
            embed = discord.Embed(
                title="📝 Evaluation Testing Waitlist",
                description=
                ("Upon applying, you will be added to a waitlist channel.\n"
                 "Here you will be pinged when a tester of your region is available.\n"
                 "If you are HT3 or higher, a high ticket will be created.\n\n"
                 "• Region should be the region of the server you wish to test on\n"
                 "• Username should be the name of the account you will be testing on\n\n"
                 "**🛑 Failure to provide authentic information will result in a denied test.**"
                 ),
                color=discord.Color.red())
            view = discord.ui.View()
            view.add_item(
                discord.ui.Button(label="Enter Waitlist",
                                  style=discord.ButtonStyle.success,
                                  custom_id="open_form"))

            # Clean up ALL messages in request channel to ensure only one button exists
            try:
                await request_channel.purge(limit=100)
                print(f"DEBUG: Purged all messages in request-test channel")
            except Exception as e:
                print(f"DEBUG: Could not purge request-test channel: {e}")

            await request_channel.send(embed=embed, view=view)
            print(f"DEBUG: Created single request button in request-test channel")

        # Setup initial waitlist messages in all existing channels
        for region in waitlists:
            channel = discord.utils.get(guild.text_channels,
                                        name=f"waitlist-{region}")
            if channel:
                try:
                    # Clean up any existing messages first to prevent duplicates
                    await channel.purge(limit=100)
                    print(f"DEBUG: Purged messages in waitlist-{region}")
                except Exception as e:
                    print(f"DEBUG: Could not purge waitlist-{region}: {e}")

                # Ensure region is NOT in opened_queues when creating initial message
                opened_queues.discard(region)

                # Create the initial message and store it properly
                await create_initial_waitlist_message(guild, region)

        # Initialize leaderboard
        await update_leaderboard(guild)

    # Start the refresh task
    if not refresh_messages.is_running():
        refresh_messages.start()
        print("DEBUG: Started refresh_messages task")
    else:
        print("DEBUG: refresh_messages task was already running")


keep_alive()
bot.run(TOKEN)