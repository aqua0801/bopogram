#!/usr/bin/env bash
# The 93M charlm ("max" tier, 12 layers x 768) and whether a large-model teacher helps
# a student of this size (prototype/docs/llm-arbiter.md: it did not at 15-31M).
#
# Usage (WSL, from training/):  bash neural/max_distill.sh
#
# 1. pre-train the max tier (train_tiers.sh max: stage A 80k + stage B 30k steps)
# 2. fine-tune it to pick candidates on the casual data (as the other tiers, 6,000 steps)
# 3. two fine-tunes on the hard web sentences + casual data, 4,000 steps each:
#    max0 learns the right answers only, max1 adds the Breeze-7B teacher (weight 1),
#    each exported and evaluated by ~/bopogram-data/neural/distill/train_eval.sh
#
# Every step resumes or is skipped when run again; a failed step is retried twice
# (e.g. out of GPU memory because something else took it). Log: logs/max_distill.log
set -uo pipefail

D=${BOPOGRAM_DATA:-$HOME/bopogram-data}
N=$D/neural
LOG=$D/logs/max_distill.log
mkdir -p "$D/logs"
cd "$(dirname "$0")/.."

step() {  # name command...
  local name=$1; shift
  for try in 1 2 3; do
    echo "== $name (try $try) $(date '+%F %T')" >> "$LOG"
    if "$@" >> "$LOG" 2>&1; then echo "== $name done $(date '+%F %T')" >> "$LOG"; return 0; fi
    sleep 60
  done
  echo "== $name FAILED $(date '+%F %T')" >> "$LOG"; exit 1
}

step pretrain bash neural/train_tiers.sh max

if [ ! -f "$N/runs/charlm_rerank_conv_max/step6000.pt" ]; then
  step rerank_conv uv run python neural/finetune_rerank.py "$N/runs/charlm_max_b/last.pt" "$N/rerank_conv" \
    "$N/runs/charlm_rerank_conv_max" --val "$N/rerank_conv_val" --steps 6000
fi

for w in 0 1; do
  step "distill max$w" bash "$N/distill/train_eval.sh" "max$w" "$w" 1.0 40 "$N/runs/charlm_rerank_conv_max/step6000.pt"
done
echo "== all done $(date '+%F %T')" >> "$LOG"
