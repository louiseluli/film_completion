#!/usr/bin/env bash
#
# Full-catalog enrichment campaign: enriches every movie/tvMovie title in
# the database (not just the recommender's quality pool), in year-range
# batches sized to ~30K titles each so no single run drags on too long
# without a checkpoint.
#
# - Idempotent: each batch skips already-enriched titles, so this script
#   can be safely re-run / resumed from any point (Ctrl+C-safe).
# - Wrapped in `caffeinate -dim` per batch so a laptop going to sleep
#   can't stall an in-flight batch for hours (see the watched-title run
#   post-mortem: repeated system sleep caused checkpoint gaps up to 2h44m
#   for 25 titles before this was added).
# - The final "NULL year" pass has no year filter and is itself paginated
#   via --batch-size, since ~114K titles have no startYear to split by.
#
# Usage:
#   ./run_full_enrichment_campaign.sh                 # run all batches
#   ./run_full_enrichment_campaign.sh --dry-run        # show batch sizes only
#   ./run_full_enrichment_campaign.sh --from 13         # resume from batch 13
#
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
source .venv/bin/activate

LOG_DIR="logs/full_enrichment"
mkdir -p "$LOG_DIR"

DRY_RUN=false
FROM_BATCH=1
while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=true; shift ;;
        --from) FROM_BATCH="$2"; shift 2 ;;
        *) echo "Unknown argument: $1"; exit 1 ;;
    esac
done

# (batch_number, min_year, max_year, label) — max_year="" means no upper bound.
# Sized to ~30-32K titles each (except the tail, which trends larger with
# modern IMDb indexing volume) from the actual per-year distribution in
# this database as of 2026-08-08.
BATCHES=(
    "1|1894|1927|1894-1927"
    "2|1928|1942|1928-1942"
    "3|1943|1957|1943-1957"
    "4|1958|1965|1958-1965"
    "5|1966|1971|1966-1971"
    "6|1972|1977|1972-1977"
    "7|1978|1983|1978-1983"
    "8|1984|1988|1984-1988"
    "9|1989|1993|1989-1993"
    "10|1994|1998|1994-1998"
    "11|1999|2002|1999-2002"
    "12|2003|2005|2003-2005"
    "13|2006|2008|2006-2008"
    "14|2009|2010|2009-2010"
    "15|2011|2012|2011-2012"
    "16|2013|2014|2013-2014"
    "17|2015|2016|2015-2016"
    "18|2017|2018|2017-2018"
    "19|2019|2020|2019-2020"
    "20|2021|2022|2021-2022"
    "21|2023|2024|2023-2024"
    "22|2025||2025+"
)

run_batch() {
    local num="$1" min_year="$2" max_year="$3" label="$4"
    local log_file="$LOG_DIR/batch_${num}_${label}.log"

    local year_args=(--min-year "$min_year")
    if [[ -n "$max_year" ]]; then
        year_args+=(--max-year "$max_year")
    fi

    echo "=================================================================="
    echo "Batch $num: $label"
    echo "=================================================================="

    if $DRY_RUN; then
        python pipeline/enrich.py --all-movies "${year_args[@]}" --batch-size 0 --dry-run
        return
    fi

    caffeinate -dim python pipeline/enrich.py --all-movies "${year_args[@]}" --batch-size 0 \
        2>&1 | tee -a "$log_file"
}

run_null_year_batch() {
    local log_file="$LOG_DIR/batch_23_null_year.log"
    echo "=================================================================="
    echo "Batch 23: NULL year (paginated, ~30K per invocation)"
    echo "=================================================================="

    if $DRY_RUN; then
        python pipeline/enrich.py --all-movies --batch-size 0 --dry-run
        return
    fi

    # No year filter left to split by (~114,765 titles) — loop until
    # everything remaining (which by now is only the NULL-year titles,
    # since every year-bounded batch already ran) is enriched.
    while true; do
        remaining=$(python pipeline/enrich.py --all-movies --batch-size 0 --dry-run 2>&1 \
            | grep -oE 'All movies: [0-9]+ remaining' | grep -oE '[0-9]+' || echo 0)
        if [[ "$remaining" -eq 0 ]]; then
            echo "Batch 23 complete — nothing remaining."
            break
        fi
        echo "  $remaining titles remaining, enriching next 30,000..."
        caffeinate -dim python pipeline/enrich.py --all-movies --batch-size 30000 \
            2>&1 | tee -a "$log_file"
    done
}

for entry in "${BATCHES[@]}"; do
    IFS='|' read -r num min_year max_year label <<< "$entry"
    if (( num < FROM_BATCH )); then
        echo "Skipping batch $num ($label) — already done per --from $FROM_BATCH"
        continue
    fi
    run_batch "$num" "$min_year" "$max_year" "$label"
done

if (( FROM_BATCH <= 23 )); then
    run_null_year_batch
fi

echo "=================================================================="
echo "Full enrichment campaign complete."
echo "=================================================================="
