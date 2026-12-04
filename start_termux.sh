#!/data/data/com.termux/files/usr/bin/bash

# Prevent CPU from sleeping when screen is off
termux-wake-lock

SESSION="tradesignal"
DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"

# Kill existing session
tmux kill-session -t $SESSION 2>/dev/null

# Start the session in the script's directory and run launch_tradesignal.sh once (no restart loop)
tmux new-session -d -s $SESSION -n "main" "cd \"$DIR\" && bash launch_tradesignal.sh"

echo "TradeSignal started in tmux session '$SESSION'."
echo "Attach with: tmux attach -t $SESSION"
