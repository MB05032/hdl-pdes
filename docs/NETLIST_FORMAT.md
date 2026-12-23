# hdlpdes netlist format (v1)

A line-oriented text format for a flat gate-level netlist. Nets are integers
`0 .. nets-1`. Lines starting with `#` are comments.

```
hdlpdes-netlist 1
design <name>
nets <N>
const <net> <0|1>            constant net
input <net> <name>           primary input (bit-level name, e.g. a[3])
output <net> <name>          primary output
clock <net>                  which input is the clock (toggled by the stimulus)
reset <net> <active-level>   which input is the reset (asserted for the first cycles)
g <TYPE> <out> <in>...       gate
```

| TYPE | inputs | function |
|---|---|---|
| BUF, NOT | A | A, ~A |
| AND, NAND, OR, NOR, XOR, XNOR | A B ... (n-ary) | as named |
| ANDNOT | A B | A & ~B |
| ORNOT | A B | A \| ~B |
| MUX | A B S | S ? B : A |
| DFF | D C | Q <= D on the rising edge of C |
| DFFN | D C | Q <= D on the falling edge of C |

Every net has at most one driver. Combinational loops are rejected.

Converters: `tools/yosys2net.py` (from a yosys `write_json` netlist mapped by
`tools/synth.sh`) and `tools/bench2net.py` (ISCAS'85/'89 `.bench`; adds a `clk`
input for the implicit flop clock). Clock and reset inputs are recognized by name
(`clk`/`clock`, `rst`/`reset`, active-low `rst_n`/`resetn`/...).

# Word-level RTL netlist format (v2)

Produced by `tools/synth_word.sh` (yosys: `proc; flatten; opt; memory -nomap -nordff;
wreduce; dffunmap`) and `tools/yosys2wnet.py`. Nets are up to 64 bits wide; values
are 2-state. By convention the files are named `<design>_rtl.net`; the loader picks
the format from the header line.

```
hdlpdes-netlist 2
design <name>
nets <N>
width <net> <w>                  net width (default 1)
const <net> <hex>                constant net
init <net> <hex>                 initial value (memory INIT words)
input <net> <name>               primary input (ports wider than 64 bits are split)
output <name> : <operand>        primary output port
clock <net> / reset <net> <lvl>  as in v1
mem <base> <size> <width> <off>  memory: word nets base .. base+size-1, address offset
c <TYPE> <out> <flags> <mem> : <operand> ; <operand> ; ...
```

An **operand** is a concatenation, LSB first, of net slices: `net` (the whole net) or
`net:lo:w` (bits `[lo, lo+w)`). `flags` is `-`, or contains `s` (A signed) and/or `t`
(B signed). `mem` is a memory index for MEMWR/MEMRD, else `-1`.

| TYPE | operands | yosys cell |
|---|---|---|
| BUF | A | `$concat`, `$slice` |
| POS NOT NEG LNOT | A | `$pos $not $neg $logic_not` |
| RAND ROR RXOR RXNOR | A | `$reduce_and $reduce_or/$reduce_bool $reduce_xor $reduce_xnor` |
| AND OR XOR XNOR ADD SUB MUL DIV MOD | A B | as named |
| SHL SHR SSHR SHIFT SHIFTX | A B | `$shl/$sshl $shr $sshr $shift $shiftx` |
| EQ NE LT LE GT GE LAND LOR | A B | comparisons (`$eqx/$nex` as EQ/NE), `$logic_and/or` |
| MUX | A B S | `$mux` (S ? B : A) |
| PMUX | A B S | `$pmux` (one-hot S selects a slice of B, else A) |
| BMUX | A S | `$bmux` |
| DFF / DFFN | D CLK | `$dff` (enables, sync and async resets lowered to muxes) |
| MEMWR | ADDR DATA EN CLK | one write port of `$mem_v2` (EN is a per-bit mask) |
| MEMRD | ADDR | one asynchronous read port of `$mem_v2` |

Semantics follow yosys's simulation library with X replaced by 0 (2-state; division by
zero returns all ones / A, where Verilator returns 0 for both). Operands wider than 64
bits are allowed only where the evaluator slices them (PMUX B, BMUX A, and the shifted
operand of shifts).

## Limitations

* One write port per memory (positive edge), asynchronous read ports only, no latches,
  cell outputs at most 64 bits wide.
* Registers and memory write ports should be clocked by an input. On a clock made by
  another register they load and run, but sample their data from before the time step,
  while Verilog delivers the new value ([DESIGN.md](DESIGN.md), section 2).
  `tools/yosys2wnet.py` warns, and `tools/partan.py` refuses such netlists. Designs with
  derived clocks belong in `tools/gsplit.py`.
