# Joining a fight

A duel strategy says who walks into a fight together, in what order, and whether a player waits a round or more before joining. This page covers setting that up, what BartleBot warns about, and what happens in a fight no step started.

!!! info "Coming in the next release"

    Everything on this page arrives in the next release. Until then, a duel strategy offers **Simultaneous entry** or one player at a time.

## Choose who walks in together { #choose-who-walks-in-together }

Open a duel strategy from **File › Browse Combat Strategy Library…**, on the **Duel Strategies** tab, or with the pencil on a duel strategy's card in the bot's **Combat** tab. Under **Combat Order**, each player is a chip, laid out the way the duel seats a team: whoever walks in first is on the right.

![The Combat Order of a duel strategy: Player 1, Player 2 and Player 3 on one band on the right, and Player 4 alone on the left, with an hourglass and 2 on its chip.](../../images/joining-a-fight/combat-order.webp)

Players on one band walk in together, in whatever order they arrive. A chip on its own walks in alone, after everyone to its right.

- **To have two players walk in together**, drag one chip onto the middle of the other.
- **To have a player walk in alone**, drag its chip to the gap between two chips, or past either end. Dragged out of a band, it walks in alone at that spot.
- **To have everyone walk in at once**, put every chip on one band.

While you drag, a line shows where the chip will land, or the chips it will join are outlined. A drop that shows neither does nothing.

From the keyboard, Tab to a chip, then press Alt+Left or Alt+Right to move it. Space, Enter or the Menu key opens the chip's menu, as a click does: **Walk in with** joins another chip's band, and **Walk in alone** takes the chip off its band.

Nothing is saved until **Save**. **Cancel** discards your changes.

## Have a player join in a later round { #join-in-a-later-round }

A player can wait outside the fight and walk in during a later round's planning phase. A hitter held back a round, for example, keeps the enemies' first attacks on the players who started the fight.

1. Click the player's chip.
2. Choose a round, **Round 1** to **Round 5**. **With the team** puts it back.

The chip shows an hourglass and the round, and the row puts the players in the order they now walk in. Everyone on a band joins together, so the round is the whole band's, shown on its leftmost chip.

Someone has to start the fight. A round that would leave a team with nobody to walk in first is grayed out in the menu, and its tooltip names the team size, such as "Nobody would start the fight with 2 players". Every team size from **Min players** up counts. With **Min players** at 2, a team of Player 1 and Player 2 must still be able to start the fight, so once one of them joins late, the other can't, while Player 3 and Player 4 still can. If **Min players** is lowered after the rounds are set, the line under **Combat Order** says which sizes nobody starts, such as "This duel starts nobody with the team with 1 player."

!!! info "Coming in the next release"

    When raising **Min players** would allow the round, the tooltip says so: "Nobody would start the fight with 2 players. Set Min players to 3 to allow this."

!!! info "What happens in the fight"

    The players with the team start the fight. A late player waits near it and walks in during its round's planning phase, or the next one if it gets there late. Joining restarts the game's planning timer and keeps every card already chosen, and the players already in hold their cards for it, so nobody casts a round without it.

    A fight that ends before a player's round leaves that player out. A late player that can't get in leaves the fight to finish without it, and the step fails, so the bot's recovery puts the team back together.

## Check what a late player costs { #what-a-late-player-costs }

A player who joins late misses the rounds before it, and changes who is last on the team until it's in. A duel strategy's card shows a ⚠ for either, and the line under **Combat Order** says what:

- **"P1 joins in round 2, so its {1} line never runs."** Player 1's strategy has a first-round line, and Player 1 isn't in the fight in round 1.
- **"P2–P4 target ally(last), which is P2 until round 2, then P1."** Their strategy aims at whoever sits last on the team, and that's Player 2 until Player 1 joins. A minion sitting after your players counts as last too.

Both are warnings, and the run goes ahead. Before a run, each one is written to the log too.

A duel strategy you pick for a bot, where nobody starts the fight with the players connected, stops the run instead: **Combat Strategy Problems** says "with 2 players connected, every player joins late", and names the rounds. **Go back** lets you fix it. **Run anyway** walks the first of them in with the team.

## Fights no step started { #fights-no-step-started }

When a player is pulled into a fight on its own, the other players help by the duel strategy that fight uses, as [When something goes wrong in a run](../running/when-something-goes-wrong.md#fights-no-step-started) describes. A helper whose step waits for a round waits for it too:

- A helper that walks to the fight waits near it, and walks in during its round.
- A helper that teleports to the fighter waits where it is, and teleports in during its round, after the others.

Every other helper joins at once. A player already in the fight fights as it is, whatever its round.
