# usage: pipeline/synth_build.sh NAME   -- generated text in ~/bopogram-data/synth/NAME (part-*.jsonl.gz) -> n-gram component -> engine config
# clean -> mix (China-usage filter) -> decontaminate -> segment -> KenLM -> config with the component, weights by EM on dev
set -euo pipefail
N=$1; D=~/bopogram-data; W=$D/synth_work/$N; R=~/bopogram; mkdir -p $W
cd $R/training
[ -d $W/clean/synth ] || uv run python pipeline/clean.py $D/synth/$N $W/clean/synth
[ -f $W/mixed/plan.json ] || uv run python pipeline/mix.py $W/clean $W/mixed
[ -d $W/decon ] || uv run python pipeline/decontaminate.py $W/mixed/synth $W/decon $R/eval/testset/testset.tsv \
   $R/eval/devset/moztw_dev.tsv $R/eval/testset/context_testset.tsv $D/eval_context/context_dev.tsv $D/personal/personal.tsv
mkdir -p $W/corpus/synth; cp -n $W/decon/part-*.txt.gz $W/corpus/synth/ 2>/dev/null || true
[ -d $W/segmented/synth ] || uv run python pipeline/segment.py run $W/corpus $D/dict/dict.tsv $D/segmented/counts.tsv $W/segmented
[ -f $W/lm/synth.binary ] || uv run python lm/train.py $W/segmented $D/dict/dict.tsv $W/lm --kenlm $D/tools/kenlm/build/bin --only synth --memory 4G
python3 - "$W" <<'E'
import json, sys, os
w = sys.argv[1]; rt = os.path.expanduser("~/bopogram-data/eval_context/judge/rt.json")
c = json.load(open(rt)); c["models"] = c["models"] + [{"path": f"{w}/lm/synth.binary", "weight": 0.1}]
json.dump(c, open(f"{w}/config.json", "w"), ensure_ascii=False, indent=1)
E
cd $R/prototype
BOPOGRAM_CONFIG=$W/config.json uv run python ../eval/tools/tune_weights.py ../eval/devset/moztw_dev.tsv --write | tail -8
echo "built $W/config.json"
