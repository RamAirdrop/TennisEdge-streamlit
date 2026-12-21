# TennisEdge on Streamlit: setup (about 15 minutes, one time)

Paper testing only. The app never places real bets.
Each rule starts with a $500 paper bankroll and bets about $5 (1%) per signal.

## 1. Create the repository
1. Go to https://github.com/new (signed in as **RamAirdrop**).
2. Repository name: `tennisedge`. Choose **Private**. Don't add a README. Click **Create repository**.

## 2. Upload the files
1. On the new repo page, click **uploading an existing file**.
2. Open the `TennisEdge-streamlit` folder on your PC, select **all the files inside it**, and drag them into the browser.
3. Click **Commit changes**.
4. Add the keep-awake job (GitHub needs it in a special folder):
   - In the repo, click **Add file → Create new file**.
   - In the name box type exactly: `.github/workflows/keep-awake.yml`
     (GitHub turns each `/` into a folder as you type).
   - Open `keep-awake.yml` from your PC folder in Notepad, copy everything, and paste it in.
   - Click **Commit changes**. You can delete the copy of `keep-awake.yml` in the main folder afterwards, or leave it.

## 3. Make a token so the app can save results
1. Go to https://github.com/settings/personal-access-tokens/new
2. Name: `tennisedge-results`. Expiration: 90 days.
3. Repository access: **Only select repositories** → `tennisedge`.
4. Permissions → Repository permissions → **Contents: Read and write**.
5. Click **Generate token** and copy it. You'll paste it only into Streamlit (step 4), never into a chat.
   (Your existing token also works if it has write access to this repo.)

## 4. Deploy on Streamlit
1. Go to https://share.streamlit.io and click **Create app** → **Deploy a public app from GitHub**.
2. Repository: `RamAirdrop/tennisedge` · Branch: `main` · Main file: `streamlit_app.py`.
3. Open **Advanced settings** → **Secrets** and paste (with your token):
   ```
   GITHUB_TOKEN = "paste-your-token-here"
   GITHUB_REPO = "RamAirdrop/tennisedge"
   ```
4. Click **Deploy**. Copy the app's address, e.g. `https://tennisedge-xxxx.streamlit.app`.

## 5. Let the keep-awake job visit the app
The keep-awake job opens the app like a visitor, so the app must be viewable without signing in:
- In Streamlit, open the app → **Share** (top right) → make sure it's **public**.
  (Only people with the link can find it; it shows paper results only.)

Then in GitHub:
1. Repo → **Settings** → **Secrets and variables** → **Actions** → **Variables** tab → **New repository variable**.
2. Name: `APP_URL` · Value: your app's address from step 4 → **Add variable**.
3. Repo → **Actions** tab → click **Keep TennisEdge awake** → **Run workflow** to test it once.
   After that it runs by itself every 3 hours.

## 6. Check it's working
- Within about a minute, **Matches tracked** should be above 0 and **Prices checked** should say a few seconds ago.
- After about 10 minutes, **Results saved to GitHub** should show a time. A `data` branch appears in your repo; that's where results are kept.
- If **Matches tracked** stays at 0 and the activity log shows errors from polymarket.com, Polymarket may be refusing Streamlit's servers. Send a screenshot to Claude.

## Good to know
- If Streamlit restarts or wakes the app, results load back from GitHub. At most the last 10 minutes can be lost.
- A signal that happens while the app is restarting is missed (the app logs it as "missed" and never buys late).
- Your PC version can keep running too. It keeps its own separate results.
- After 3 weeks, ask Claude to analyse. Your results are the `tennis_edge.db` file on the `data` branch:
  download it and put it in your Tennis data folder.
