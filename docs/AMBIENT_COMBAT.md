# Ambient combat

An ambient fight is one no `handle_combat` node started: a mob pulls a player in while the bot is
doing something else. The ambient combat watcher (`BotMachine._ambient_combat_watcher`) takes it
over, brings in whoever can help, fights it, and leaves everyone somewhere a second fight is
unlikely to find them. Issue #116; fleeing is #111.

The session lives in `bartlebot/bot/ambient_combat.py` (`AmbientSession`). The machine's part is
detecting the fight, getting the running node out of the way, and acting on how the session ended.
The fight itself is bartleby-core's, since BartleBuddy fights with it too (BartleBuddy #31, Stage 2):
`bartleby.runtime.combat.fight` runs each player's combat and flees (`CombatRun`, `FightWatch`), and
`bartleby.runtime.combat.hold` holds the first cast (`FirstCastHold`) and a late helper's round
(`RoundHold`). Resolving the strategy and joining the fight stay BartleBot's, in
`bartlebot/nodes/combat_runner.py`.

## How the game behaves

These come from playing the game, not from the code. Nothing in memory says any of them, so do not
design around a guess: ask.

- **Battles start by proximity.** A mob pulls a player in when the player comes within a fixed
  radius. Mobs walk fixed paths per zone and do not chase. Client lag can make the pull happen from
  what looks like ~900 units away (#117).
- **The planning timer.** Each round gives 30s to pick a card, counted from when cards become
  selectable (`DuelPhase.planning`). It **restarts at 30s whenever a player joins**, so helpers
  have time to arrive and a full group can be in by round one.
- **Porting to a player in a fight works** through the friends list, unless the zone blocks
  teleports. Inside a dungeon it depends on the dungeon. Teleport to Leader is never tried: the
  group HUD hides in battle, so the group record proves no one in the fighter's group
  (`port_map.port_waves`).
- **Realms are the hazard.** Teleporting to a duel circle's coordinates from another realm starts a
  *separate* fight. Clients in one zone on different realms are normal for reagent bots.
- **The ghost window.** After a fight, a player cannot be pulled into another for 30s if it stays
  completely still. From its first movement the protection lasts only about 4-5s, and rotating and
  teleporting both count as movement.
- **Standing where a fight ended invites another one** (the concern behind #117). Preventing that
  is most of what this document is about.
- **Fleeing** puts a player in its world's hub, as a teleport would, with **empty mana**. The hub
  always has mana wisps close to where fled players land. Flee is never disabled, but can only be
  clicked during planning.
- **A player defeated in a fight the group wins** comes back with 1 health and otherwise behaves as
  if it had won.
- **The world hub is always safe.**
- **Two idle rounds raise "You Are Idle"** (`WorldView/CombatAFKWindow`, lang keys
  `GUI:CombatAFKTitle` and `GUI:CombatAFKMessage`). A player that has not chosen a card or passed
  by the end of two planning phases in a row gets it, and its turn is passed for as long as it is
  up. Flee (the center button) flees with no confirmation; Return (the right one) puts the player
  back to choosing cards.
- **Logging out in battle** works through Esc → Quit, but not while "You Are Idle" is up, and
  not through the spellbook, which will not open in battle (the relog node's route). Esc opens
  the spellbook's own settings page at any point in a fight, so Quit is the same
  `SETTINGS_QUIT_BUTTON_PATH`; then come a loading screen and character select. A player
  that logs back in beside a mob is pulled into a fight on arrival.

## Getting the node out of the way

The watcher polls every client's `in_battle()`. It skips while the FSM is in `handle_combat`, which
is already fighting, and re-checks that once it holds its lock, since the FSM can enter
`handle_combat` while the reads are out. Then it pauses the FSM and **cancels the running node**
(`_preempt_node`), and waits for the loop to park before it moves anyone.

- **Why cancel rather than pause.** Pausing stops the loop only at the next node boundary, which
  leaves the node free to walk a client the watcher is fighting with.
- **The cancelled state runs again from the start** when the watcher resumes: no result, no
  transition, no counters. `_preempted` is how the loop tells this cancel from a stop, and
  `resume()` clears it, because a node that finished just before the cancel landed never consumes
  it. Then the FSM has already moved on, and running the next state is correct.
- **Why wait for the park.** Once parked, nothing the node started is still running, and
  `machine.log()` files under the machine rather than the cancelled node, so the node helpers the
  session reuses log correctly without being told how.
- **Never cancelled by the watcher:** `handle_combat` and `relog` (`machine.NEVER_PREEMPTED`). Crash
  recovery is the exception: it cancels `handle_combat` too (see "A client that crashes mid-fight"). Relog is itself the
  recovery, and it waits for every player to be out of battle before logging anyone out, and again
  before re-forming the group, so the session fights alongside it rather than against it. For those, and for a node that does not park within
  `PREEMPT_PARK_TIMEOUT`, the session runs with `may_move=False`: it fights for whoever is in battle
  and moves nobody.

Nodes already had to cope with cancellation, since `stop()` cancels after its grace period.
`bartlebot/nodes/CLAUDE.md` has what that asks of a node, chiefly never swallowing
`CancelledError`.

## Leases

Every fight takes its clients on the app's one arbiter (epic #301), as `Owner.COMBAT` with the
detail "casting", **one round at a time**: `combat_runner.casting_hold`, handed to core's
`CombatRun(hold=)` by the session and to `run_fight(hold=)` by `handle_combat`. A round's reads,
its card clicks and a flee happen inside it; between rounds, during the animations, the client is
free. A whole-fight lease would hold every resize for a fight's minutes and protect nothing more,
since no card is clicked between rounds.

- **The session takes no lease of its own before it fights.** The node is cancelled first, so
  nothing of the node's still holds a client when the first round asks for it. A node's walk the
  first round does take is over, and the node runs again afterwards as above. A `Preempted` that
  reaches the run loop from a node's own step, taken by a fight or a recovery, is handled the same
  way: the state runs again, never its failure edge (`BotMachine.run`).
- **A round never shares its client with the dialogue watcher.** The watcher skips a client a
  round holds and tries again on its next poll (`bartlebot/bot/CLAUDE.md`).
- **A relog outranks a round.** `relog.log_out_and_in` holds `Owner.RECOVERY` on its client from
  Quit to back in the world, so a round still casting for that player gives it up, and a round
  asking during the relog waits for it.

## The session, in order

Players are named by number in every log line (P1, P2), never by name.

1. **Group the fighters and find helpers.** `read_sightings` for every client. A client not in
   battle is a **helper** when it is proven to share a fighter's realm: it has the fighter loaded
   now, or `machine.are_together` says so. `bartleby-core/docs/PLAYER_REALMS.md` has how that is known.
2. **Port the rest (Phase B).** Every other client ports to the first fighter with `port_waves`,
   then joins like a helper, unless the bot is Separate (`player_realms.machine_is_separate`) or
   `machine.port_map` is None. Then they are left where they are. A refused port (a dungeon that
   blocks it, or no route) is logged and dropped; the fight goes ahead without that player.
3. **Record each helper's start before it moves:** its zone, its position, and `mob_clearance`
   there. After the fight everyone stands in the duel circle, which may be too far away to have
   those mobs loaded, so their clearance has to be read now.
4. **Join.** Each helper runs `combat_runner.join_fight`, which walks it into its fight's center
   (`walking.walk_clients(..., fight=True)`: stepping on an active duel circle pulls a wizard in),
   aiming again every `COMBAT_TP_RETRY_INTERVAL` and giving up once `ENTER_COMBAT_TIMEOUT` has passed
   in waits, the walking not counted, or once the fight is over. A fight walk leaves the mobs at
   the circle out of its watch, which would otherwise wait on them forever, and avoids every other.
   A helper a port has already landed in the duel does not walk.
   A center the walk cannot reach, or reaches without being taken in (an obstacle the fight
   cleared is still solid in the zone's map), marks the center blocked for the whole fight, and
   every later attempt walks to a player already in it instead (#157).

   **A late helper waits for its round** (#353). An ambient fight staggers only by the duel it
   resolves to: a helper in a step of that duel's entry with a round (`docs/COMBAT_CONFIG.md`,
   *Stagger joining*) joins during that round's planning phase, and every other helper joins at
   once, as above. A duel with no late step runs exactly as it always has.
   - **One that walks** goes first to its hold point, `FIGHT_HOLD` short of the fight's published
     center on the route a walk there would take (`combat_runner.wait_turn_near_spot`), or waits
     where it stands when it is that near already. Then `combat_runner.join_late` watches the
     fight through the players of ours already in it (core's `wait_for_planning`), never on a
     timer, and walks it in at the first planning phase of its round or a later one: one that
     reaches its hold point after its round's planning phase has ended walks in at the next.
   - **One that ports** cannot wait short of the fight, since a port lands it at the fighter,
     often in its circle. It waits where it stands, on another realm or in another zone, until
     the team's port wave is done, so two waves never run at once. Then it watches the round
     through the fighter's fight and ports in during it, joining as any porter does.
   - **Pulled in before its round**, on the way or where it waits, it fights there: a join round
     can't undo an entry. The same goes for a **fighter whose step is late**: it is already in,
     and fights as it is, logged at DEBUG.
   - **Only a helper waits.** A player in a late step that isn't helping (another realm in a
     Separate bot, no port routes, a refused port) is never waited for, and neither is anyone in
     a session that moves nobody (`may_move=False`). A player crash recovery relaunched joins at
     once, whatever its step, so a player that can't get back in is known at once.
   - **Called off** once a flee is called for, or once nobody of ours is in battle: walking onto a
     circle being fled, or one a fight has left, would start a fight of its own. A late helper
     that never got in goes where any helper that never got in goes after the fight.
5. **Hold the fighter's first cast** until every helper for its fight is in or has given up, or
   `AMBIENT_HELP_HOLD` (20s) has passed since the **anchor**: the later of the fighter's first
   `planning` phase and the most recent join, since each join restarts the game's timer. If the
   phase cannot be read, the anchor is the detection. With no helpers the fight starts at once.
   Each fighter's hold is core's `FirstCastHold`, asked by `AmbientSession._released`.

   **A late helper is no part of the first-cast hold.** Each round's casts wait for the late
   helpers walking in during it, or due by it and still on their way to their hold point, under
   core's `RoundHold` with the same 20s rule, held at the start of each planning phase before the
   flee vote. The round hold is told which fight each player joins (`RoundHold(fight_of=)`, from
   `FightCenter.fight_key`), so a late helper holds only its own fight: two fights are never in
   step, and a fight on another realm, or a bystander's second fight, casts without waiting for
   it. The session calls the hold's `joined` and `gave_up` itself, since it starts each combat
   itself. Once the first-cast hold releases a fighter, the round hold is told when that round's
   timer last started (`RoundHold.planning_began`), the later of the planning phase and the
   joins it waited for: counting from its own first ask instead, the two holds in a row could
   run past the game's 30s timer. A late player still to join counts as able to deal damage in
   its own fight, so no round there counts toward fleeing until it is in or has given up.
6. **Fight everyone in battle.** Until no client is in battle and every combat task is done, any
   client seen in battle gets its combat run with **its own slot's** strategy
   (`resolve_combat(..., num_clients=len(clients), ambient=True)` gives one per slot): a helper,
   a client that walked into the fight, a bystander pulled into a second one. Drops are polled
   for every participant. Only a late step orders who joins, so the seats are whatever order
   the players arrived in, but the run is handed the duel's order (`CombatRun(order=)`, its
   entry's `team_order`: `docs/COMBAT_CONFIG.md`, *Stagger joining*), which wizsprinter counts
   `ally(last)` through. So a bot on the shipped defaults runs Default
   Team Duel, and its supports buff P1 wherever P1 sat; `docs/COMBAT_CONFIG.md` has the rest.
7. **Afterwards**, per fight: a won one as below, a fled one by collecting wisps in the hub where
   the flee left its players.

### After a won fight

**Nobody moves until the move.** Only reads happen before it; the first movement starts the 4-5s
window instead of the 30s one.

1. **Wisps.** Anyone under 50% health or mana (`WISP_BELOW`, `collect_wisps`' own thresholds) makes
   the fight's players collect: to full, `WISP_COLLECT_TIMEOUT`, safe wisps only. A player
   defeated in a won fight is at 1 health, so it always does. Only the players short of a wisp's
   kind walk to it, all at once; the rest stand still and keep the 30s window. Only simultaneous
   arrivals share a wisp, and walking players never arrive at one moment, so one that arrives
   after the wisp is taken goes on to the next.
2. **Choose where each player goes.**
   - **A helper still in the zone it started in goes back to its own start.** The bot put it there
     and it stood there through the whole fight without being pulled in, which is the strongest
     evidence of a safe spot there is. A helper ported from another realm of this zone goes back
     to its start *on the fighter's realm*; in a Together bot that is where it belongs anyway.
   - **Everyone else** -- the fighter, and a helper ported in from another zone, whose start is
     coordinates in a zone it has left -- goes to **the nearest anchor in its zone**: a helper's
     start in this zone, or where any client that fought nobody stands now, **on any realm**, each
     at least `SAFE_RADIUS` (1500) clear of mobs. A walk keeps the player on its own realm, so
     another realm's spot is fair.
   - **No anchor: the world hub.**
3. **Walk there, and check on arrival.** Each player walks to its spot (`AmbientSession._move`),
   around the mobs with Avoid Mobs on. A walk that fails (no route, blocked), or ends within
   `SAFE_RADIUS` of a mob, sends that player to the hub. A fight met on the way waits for no
   preempt, since the session is the one running: the player goes to the hub, which fails while
   it is in battle, and the session ends in recovery. Walking, the 4-5s window is long gone by the
   time a far spot is reached, which is why the walk itself avoids the mobs.

A helper that never got into the fight goes through the same choice if it had moved.

**Getting to the hub** is `teleport_to_world_hub.run` with the hub of the player's current world
(`zone_nav.load().world_of(zone).hub`). It waits out the button's cooldown, up to 30s; clicking the
button is not movement, so the ghost window holds while it waits. From inside a dungeon it confirms
the exit warning, which abandons the dungeon; the bot goes to recovery anyway. A world missing from
the navigation map, or a failed teleport, goes straight to recovery: the relog takes the player out.

## How a session ends

- **Every participant and helper is back in the zone it started in:** resume, and the interrupted
  state runs again from the start. A fighter's starting zone is its zone at detection; bystanders
  never moved.
- **Otherwise** -- anyone went to the hub, fled, or came from another zone -- `force_state` to the
  bot's `recovery_state`, then resume.
- **An exception in the session** also goes to recovery. The resume is in a `finally`: without it,
  one unreadable strategy leaves the run paused for good.
- **The resume gives back only the watcher's own pause** (`PauseHold.AMBIENT`). A Pause pressed
  during the fight, or crash recovery's for a client that died in it, outlasts the fight, and the
  log says who is still holding the bot. Resuming outright once ran nodes on a short team while a
  dead client was still being relaunched.
- **A bot with no `recovery_state`** runs the interrupted state again, with a WARNING.
- **A fight that did not end after a flee was called for** goes to recovery without moving anyone:
  a player still in battle cannot be moved.

**Solo bots** have no anchor, so every ambient fight one wins ends in the hub and then recovery
(for most bots, a soft relog of a few seconds). That is accepted: it is rare, and cheap.

## Fleeing and the flee limit

A fight is fled by every one of our players in it, never by one alone (core's `bartleby.runtime.combat.fight.FightWatch`):
once several planning phases in a row count against it, or once the fight runs past its time limit
(`AMBIENT_COMBAT_MAX_DURATION` here, `max_duration` in `handle_combat`, both 600s).

A planning phase counts only when all of these hold:

- **Its round is past every numbered `{N}` line** among our players' strategies in the fight. A
  fixed 3-round wait made a strategy with a late hit impossible, and a strategy that names a
  later round has more to do there. A strategy of repeating lines holds nothing back.
- **None of our players holds a castable damage card.**
- **No enemy carries damage over time**, or damage deferred to a later round.
- **None of our players used a card on its last turn**: a cast (a fizzle included), an enchant,
  a discard or a draw, which wizsprinter reports as `turn_acted`. A large deck can take many
  turns to reach a hit. A move's success doesn't say this: a pass succeeds, and so does a
  discard with nothing to throw away. Cards run out, so a team that keeps casting passes in the
  end, short of Reshuffle or anything else that puts cards back, and the time limit covers that.

The case left over is a strategy of repeating lines whose players all pass 3 turns running to
save pips for a hit in hand: grayed for want of pips, it reads as no hit. Until something tells
that apart from a card that can never be cast, number the hit's round.

`AMBIENT_FLEE_LIMIT` (3) flees within `AMBIENT_FLEE_WINDOW` (600s) stops the bot with a reason the
user sees (`BotMachine.note_flee`), counting `handle_combat`'s flees and the watcher's alike.
Without it, fight, flee, recovery, fight never trips the same-state or no-match limits, because the
states keep changing.

## The idle popup

"You Are Idle" means nothing of ours fought two rounds of a fight. It was first seen after a
`handle_combat` timeout fell through to a relog with players still fighting, and after players
logged back in beside a mob and were pulled into a fight while the group survey held the social
window open over the cards (#203). Relog now waits fights out; the popup's watcher
(`BotMachine._combat_idle_watcher`) is the net for whatever else leaves a fight unanswered.

It polls every `COMBAT_AFK_POLL_INTERVAL`, while the bot runs and while the ambient watcher holds
it paused; a pause the user asked for, or one held for client recovery, is left alone. On a
popup it clicks Flee under `Owner.COMBAT`, as a fight's own flee is, so it waits for a round still
being cast for that player (every step of a round has a time limit), and then:

- **During an ambient session**, it tells the session (`AmbientSession.note_fled`). The fight ends
  as a fled one: wisps in the hub, counted toward the flee limit, then recovery.
- **During a relog**, it does nothing more. The relog is the recovery already.
- **Otherwise**, it counts the flee and cancels the running node, **handle_combat included**, then
  sends the bot to its recovery state. handle_combat is the one the ambient watcher spares, but a
  fight it was running has just been fled, and left alone it would report that fight as won.

Flee rather than Return, because by the time the popup is up nothing says what the players were
in the middle of, and the hub is always safe.

**Crash recovery** holds the FSM paused while it relaunches a client, which keeps both watchers
off: a fight under way at the crash, or one the relaunched client logs back into, goes unanswered
for the whole recovery. So once every client is back, and before the group is re-formed,
`ClientManager` calls `BotMachine.settle_fights`. It flees every idle popup, then runs a session
for anyone still in battle. The bot goes to its recovery state afterwards either way.

## A client that crashes mid-fight

- **The node is cancelled, handle_combat included.** A pause does not stop a node, and
  `run_fight` carries on when one player's combat raises, so a `handle_combat` node whose fight a
  client crashed out of is still fighting it with everyone else when recovery settles. Left
  running, it and the session both cast for the same players, from two strategies. That lost a
  boss fight once. `settle_fights` cancels whatever node is running, sparing only relog, and the
  session fights with that node's own strategy rather than the ambient default.
- **The relaunched player tries to get back in**, as any helper does: by teleport if it is known
  to share the fight's realm, else by port.
- **If it cannot, everyone still in the fight logs out.** That is usually a dungeon that refuses
  the port, with the relaunched player standing at its entrance. The session stops fighting at
  once and hands those players back (`SessionEnd.log_out`). Recovery logs them all out at once
  with Esc → Quit (`relog.log_out_and_in(..., in_battle=True)`), which takes seconds and closes
  nothing. A player that never gets past Quit is still in the fight. It is closed instead, the way
  a relog closes it, and the next pass of the queue relaunches it. A player past Quit that cannot
  finish has already been handed to crash recovery by the relog code, as the relog node does.
  Logging out inside a dungeon puts a character back at its entrance, so the whole team comes back
  together there and the bot resumes at its recovery state. This happens once per recovery: the
  second settle fights whatever it finds.
- **A player recovery could not log back in is never logged out.** If any of them has a recovery
  gap (no account, no stored password), nobody is closed, and the fight goes on without the
  relaunched player.
- **Stop ends it.** A session stops casting at its next poll once the bot is stopped, and moves
  nobody afterwards. Recovery skips the regroup too, since the clients are the user's again.

## Pitfalls

- **Keep still until the move.** Anything that turns or moves a participant between the end of the
  fight and the move wastes the 30s ghost window.
- **The mob check only sees loaded mobs** (about 3800 units, per #130's probe). That is why a
  helper's clearance is read before it leaves, and why every move is checked on arrival.
- **A clear reading is a snapshot.** Mobs walk fixed paths, so a patrol can still pass. That is why
  a spot someone has *stood on* ranks above anything measured once.
- **Never aim a helper at a center on another realm.** It starts a second fight.
  `FightCenter(share=...)` enforces it, and `join_fight` with no `find_target` never aims at "the
  closest mob" either; do not bypass either.
- **Read the duel phase and duel center only while `in_battle()` is true.** Outside a fight the duel
  struct holds the last fight's data.
- **Never port a Separate bot's players.** A port moves the porter onto the target's realm, which is
  exactly the split the bot is built on.
