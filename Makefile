.PHONY: check list

check:
	python3 -m unittest discover -s tests -v
	python3 -m compileall -q workload_tests tools

list:
	python3 -m workload_tests list
