.PHONY: mutcheck

mutcheck:
	@echo "Running mutation checks on changed files..."
	@mkdir -p /tmp/mutcheck
	python3 scripts/mutation_check.py copy --dest /tmp/mutcheck/tree
	python3 scripts/mutation_check.py map --copy /tmp/mutcheck/tree --out /tmp/mutcheck/map
	python3 scripts/mutation_check.py gen --copy /tmp/mutcheck/tree --diff HEAD --out /tmp/mutcheck/m.jsonl
	python3 scripts/mutation_check.py run --copy /tmp/mutcheck/tree --map /tmp/mutcheck/map --mutants /tmp/mutcheck/m.jsonl --out /tmp/mutcheck/run
	python3 scripts/mutation_check.py report --out /tmp/mutcheck/run
