# kinteq

A Lichess BOT that plays chess and talks trash about it.

**Play it:** [lichess.org/@/kinteq](https://lichess.org/@/kinteq) — send a
standard blitz, rapid, classical, or correspondence challenge and it accepts
automatically while it's running. Variants are declined. It's an officially
flagged BOT account, so rated games against it are legitimate.

## The engine

`kinteq_bot.py` is a self-contained Lichess Bot API client with a built-in
alpha-beta engine — no external engine binary:

- Iterative deepening (max depth 6) under a per-move time budget derived
  from the game clock, so it can't flag from one long think
- Transposition table, killer/history + MVV-LVA move ordering, null-move
  pruning, late-move reductions, check extensions, capture quiescence with
  delta pruning
- Aggressive evaluation on top of material + piece-square tables:
  king-attack bonus escalating with attacker count, pawn storms near the
  enemy king, mobility, bishop pair, rook open files and 7th rank, passed
  pawns, pawn-shield king safety. Mates and free material are always taken;
  aggression never overrides hanging a piece
- A small weighted opening book (Ruy Lopez, Italian, open Sicilian as
  White; Sicilian, Caro-Kann, King's Indian as Black — never the French)
  so first moves vary game to game
- Small randomisation among near-best moves (`KINTEQ_RANDOM_CP`, default
  20; mates are never randomised away). `KINTEQ_MAX_DEPTH` tunes depth

It listens on `/api/stream/event`, plays each game from its game stream,
and reconnects if a stream drops. Run only one copy per token — Lichess
allows a single event stream.

## The chat voice: Tanam Balci

Kinteq talks in the player chat room like a chess.com bot, in the voice of
Tanam Balci. The register is *insulting sarcasm*: the sarcasm is the
delivery, the insult to the specific opponent is the payload — fake praise
for incompetence, mock congratulations, condescending grading, in plain
words about a concrete thing (the piece you just hung, your rating versus
your play, the 40 seconds you spent finding that move). The signature line
is "nice one magnus" — like "nice one einstein," but specified to the
arena, because Tanam prides himself on his insulting ability.

- 456 lines in 56 pools, dry, minimal, lowercase. About a third of them
  curse, with Tanam's placement: intensifiers, interrogative infix
  ("how the fuck is that 1650 chess"), standalone "fuck." for his own
  blunders
- It keeps a dossier on you during the game — username, rating, opening,
  blunders and what was hung, draw offers, takebacks, think time — names
  you from your behaviour (london merchant, draw merchant, glacier,
  magnus if you hang your queen) and calls your first blunder back later
- The French Defense triggers an irrational hatred of France (croissants
  exempt). Kinteq's own book never plays the French
- A genuinely good move earns rare, backhanded respect. Weak players
  (rating ≤ 1100) get a protected register: no profanity, diagnosis not
  torment
- Rate-limited: max 9 messages per game, at least 5 plies between optional
  lines, max 4 chat replies, no repeats within a game. Chat is
  fire-and-forget and can never delay or break move play. It never claims
  to be human
- Disable chat entirely with `KINTEQ_CHAT=0`

## Running your own

You need a Lichess account flagged as a BOT (irreversible — it can then
only play as a bot) and an OAuth token for it with scopes
`challenge:read`, `challenge:write`, and `bot:play`.

```sh
pip install python-chess
export LICHESS_TOKEN=<your bot token>
python3 kinteq_bot.py run        # listen for challenges and play
python3 kinteq_bot.py account    # print the bot account as Lichess sees it
python3 kinteq_bot.py challenge USERNAME --minutes 5 --increment 3
python3 kinteq_bot.py self-test  # offline engine + chat tests
```

The token is read from the environment only; it never lives in the code.

## License

MIT — see [LICENSE](LICENSE).
