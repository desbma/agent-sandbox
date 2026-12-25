sources := $(wildcard *.dot)

all: $(sources:.dot=-light.svg) $(sources:.dot=-dark.svg)

%-light.svg: %.dot
	dot -Gbgcolor=transparent -Tsvg $< -o $@

%-dark.svg: %-light.svg svg-dark
	./svg-dark $< $@
