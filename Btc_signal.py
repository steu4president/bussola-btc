name: Bussola BTC Signal

on:
  schedule:
    - cron: '*/15 * * * *'
  workflow_dispatch:

permissions:
  contents: write

jobs:
  check-signal:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Esegui lo script del segnale
        env:
          NTFY_TOPIC: ${{ secrets.NTFY_TOPIC }}
        run: python3 btc_signal.py --notify --topic "$NTFY_TOPIC" --log

      - name: Salva lo stato aggiornato nel repository
        run: git config user.name "github-actions[bot]" && git config user.email "github-actions[bot]@users.noreply.github.com" && git add signal_state.json signal_log.csv && (git diff --staged --quiet || git commit -m "Aggiorna stato segnale") && git push

