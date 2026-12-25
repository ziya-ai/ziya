#!/bin/bash
set -e

echo "Running mutation checks on changed files..."
mkdir -p /tmp/mutcheck

echo "1. Copying tree..."
python3 scripts/mutation_check.py copy --dest /tmp/mutcheck/tree

echo "2. Mapping tests..."
python3 scripts/mutation_check.py map --copy /tmp/mutcheck/tree --out /tmp/mutcheck/map

echo "3. Generating mutants for uncommitted changes..."
python3 scripts/mutation_check.py gen --copy /tmp/mutcheck/tree --diff HEAD --out /tmp/mutcheck/m.jsonl

echo "4. Running mutation checks (exec arm only)..."
python3 scripts/mutation_check.py run --copy /tmp/mutcheck/tree --map /tmp/mutcheck/map --mutants /tmp/mutcheck/m.jsonl --out /tmp/mutcheck/run

echo "5. Report:"
python3 scripts/mutation_check.py report --out /tmp/mutcheck/run
