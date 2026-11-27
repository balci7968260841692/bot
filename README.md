# Trench Trivia

A multiplayer party game where you win by giving **correct answers that nobody else thinks of**.
It's inspired by daily "rare answer" trivia games like Krillion, rebuilt for friends playing live in the same room code.

## How a game works

1. One person creates a room and shares the 4-letter code (or the invite link).
2. Everyone gets the same prompt, like *"Name a breed of dog"*, and has a set number of seconds to answer.
3. If an answer isn't on the list you can try again until time runs out. Small typos are accepted.
4. Each accepted answer is ranked from common to obscure, and the rank sets its depth tier:

   | Tier | Points |
   |---|---|
   | Surface | 10 |
   | Shallows | 20 |
   | Reef | 35 |
   | Twilight Zone | 55 |
   | Midnight Zone | 75 |
   | Hadal Trench | 100 |

5. **Multiplayer twist:** if other players give the same answer as you, everyone who gave it drops one tier for each match.
6. Every point is 10 m of depth. The deepest diver after all prompts wins.

## Run it

```bash
npm install
npm start          # http://localhost:3000
```

Set the `PORT` environment variable to change the port.

## Playing with friends

**Same Wi-Fi:** run `npm start`, find your computer's local IP (e.g. `192.168.1.20`), and have friends open `http://192.168.1.20:3000`.

**Over the internet, quick:** keep `npm start` running and open a tunnel in another terminal:

```bash
npx cloudflared tunnel --url http://localhost:3000    # or: npx localtunnel --port 3000
```

Then send friends the public URL it prints.

**Over the internet, always on:** deploy to any Node host that supports WebSockets (Render, Railway, Fly.io, Koyeb).
Use build command `npm install` and start command `npm start`. The app reads `PORT` from the host.

## Adding prompts

Edit `prompts.js`. List answers from **most common to rarest**, and use `|` for aliases (`"usa|united states|america"`).
