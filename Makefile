CXX ?= g++
CXXFLAGS ?= -O2 -g -march=native
CXXFLAGS += -std=c++20 -Wall -Wextra -pthread
SRC := $(wildcard src/*.cpp)
OBJ := $(SRC:src/%.cpp=build/%.o)

all: build/hdlpdes

build/hdlpdes: $(OBJ)
	$(CXX) $(CXXFLAGS) -o $@ $^

build/%.o: src/%.cpp $(wildcard src/*.h) | build
	$(CXX) $(CXXFLAGS) -c -o $@ $<

build:
	mkdir -p build

designs:
	$(MAKE) -C designs

test: build/hdlpdes
	python3 tools/test.py

clean:
	rm -rf build

.PHONY: all designs test clean
