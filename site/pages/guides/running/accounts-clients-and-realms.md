# Accounts, clients and realms

BartleBot can run one game or several at once, each in its own tile of the game view. This page covers saving your accounts, launching and connecting games, running a team of players, and keeping them on one realm or apart.

## Add your accounts { #add-your-accounts }

An account is one Wizard101 login. BartleBot uses it to launch the game, log in, and launch it again after a crash.

1. Open **Launch › Manage Wizard101 Accounts…**, or **File › Settings…** and the **Game** tab.
2. Select **Add Wizard101 account**, and enter the username and password. An **Alias** and a **Color** are optional. The color marks the account's card, and the frame around its game window while it has focus.
3. Select **OK**.

Passwords are stored in Windows Credential Manager. To change one, edit the account and type the new password. Leave it blank to keep the one saved.

## Launch the game

Before any game is open, the game view shows Quick Launch, with your accounts on the left and your launch profiles on the right. Select one and select **Launch**, or double-click its card. The **Launch** menu has the same choices, and launches more games once some are open.

BartleBot logs in and presses Play on the character you played last. To pick the character yourself, turn off **Automatically select a character** in Settings › Game. Recovery after a crash uses the same setting, so with it off a relaunched game waits at character select for you.

A game you start from Wizard101's own launcher connects too: BartleBot finds every open game window and hooks it. To be brought back after a crash, its account has to be launched from BartleBot at least once.

## Run several players together

A launch profile starts several accounts at once, in the order you give them, so the first is Player 1. Add one with **Add launch profile** in Settings › Game. Setup's **Which accounts do you play together?** page makes the first one.

- **Player numbers** follow the order of the cards in the **Players** tab. Drag a card to reorder the players while no bot runs.
- **Grouping**: with **Automatically group players** on, in Settings › Bot, a run puts every player in one group before its first step, and again after a crash. Every account must be on the others' friends lists.
- **Teleporting to each other** goes through the friends list. When the players are in one group, [Sync in Zone](../../reference/teleportation.md#sync-in-zone) and potion refills use the game's quicker **Teleport to Leader** to reach the group's leader, outside a fight. BartleBot turns off the game's quick friend teleport in the games it launches, since it closes the list on a click. A game you started yourself keeps your own setting, and the **Safety Check** says so before a run. Turn **Dblclick Go To Friend** off in the game's **Options › Gameplay Options 4**.
- **Unhook** and **Rehook**, on a player's card, take a game out of BartleBot's control and give it back, leaving the window open.

## Fit the game windows

Each game sits in a tile of the game view, and the tiles share its space: one fills it, two sit side by side, and three or four share a grid. The size each game launches at is **Default game resolution**, in Settings › Game.

BartleBot doesn't launch a game that wouldn't fit. A profile that doesn't fit is grayed, with the size it needs and the space there is. Lower the resolution, launch fewer games, or drag a sidebar's edge to give the game view more room.

### Let games shrink to fit { #let-games-shrink-to-fit }

!!! info "Coming in the next release"

    **Resize running games** arrives in the next release.

With two or more games open, BartleBot can change a running game's size to fit its tile, so you can give the bot canvas or a sidebar more room while you make or run a bot. Turn on **Resize running games** in Settings › Game. It's off at first.

- Drag the edge between the game view and the canvas or a sidebar. When you stop, each game too large for its tile shrinks to the largest size that fits, in about a second, without restarting. Give the game view room again and each game grows back, never past the resolution it launched at.
- A lone game always keeps its own size.
- While a bot runs, the games still fit their tiles, but none goes below 800x600, or 854x480 for a widescreen game. When you start a bot, a game smaller than that grows back to it, and the game view takes the room it needs to show every game whole. A game launched smaller than that keeps its own size.
- While games are launching, nothing is resized until the launch is done. That includes a game BartleBot relaunches during a run after it closed.
- A game goes back to its own size when you unhook it, when you drag it out of its tile, when you turn the setting off, and when you quit.

!!! info "Why a run keeps games at 800x600 or larger"

    Every bot has been made and tested with games at 800x600 and larger. A game shrunk below that could put a button somewhere a step doesn't expect it, so during a run no game goes smaller. A game changes size only between the bot's clicks, never in the middle of one.

## Choose whether players share a realm

Players on different realms are in different fights and different dungeons. The [**Player Realms**](../../reference/options.md#player-realms) option, in the bot's **Options** tab, says how a bot arranges them:

- **Together**, the usual choice: every player on one realm. A player found on another realm is brought to the others before a fight or a dungeon.
- **Separate**: each player keeps its own realm, and BartleBot never moves one onto another's. Reagent collectors use it, so players don't compete for the same spawns.

A bot with a step that brings everyone onto one realm, such as [Teleport to Friend](../../reference/teleportation.md#teleport-to-friend) or [Open Skeleton Key Door](../../reference/zone-entry.md#open-skeleton-key-door), can't be Separate, and the row says why. With one player, there's nothing to arrange and both choices are grayed.

[**Favorite Realm**](../../reference/options.md#favorite-realm), in Settings › Bot, is where [Change Realm](../../reference/utility.md#change-realm) and [Sync in Zone](../../reference/teleportation.md#sync-in-zone) send players. A game BartleBot launches also gets the game's Remember Realm option, so a relogged player comes back to the realm it left.

## Players who aren't yours

A dungeon with a player in it who isn't on your team fails to enter, and the bot takes its recovery path. Another player in a fight breaks the bot's combat.

Team-Up is the exception. With [**Team-Up**](../../reference/options.md#team-up) on, an [Enter Dungeon](../../reference/zone-entry.md#enter-dungeon) step joins the game's Team-Up queue, which can take up to an hour and brings in players who aren't yours. [**Minimum Team Size**](../../reference/options.md#minimum-team-size) is how many the queue waits for. With more than one of your players, each queues alone and may land in a different copy of the dungeon. The bot brings them together when they arrive, and stops if the game refuses. The **Safety Check** says so before the run.
