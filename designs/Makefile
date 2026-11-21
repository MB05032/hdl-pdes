# Build netlists for all benchmark designs: gate level (<d>.net, via tools/synth.sh)
# and word-level RTL (<d>_rtl.net, via tools/synth_word.sh) from the same Verilog.
TOOLS := ../tools
NL := netlists
RTL_DESIGNS := mac4 fir16 crc_bank systolic8
RTL_ONLY := systolic16
CPU_DESIGNS := picorv32_rand picorv32_mc4
MDSOC := mdsoc_2x2 mdsoc_2x4 mdsoc_4x2
# variants for the split-runtime experiments: link latency sweep, all stores off-die
MDSOC_VAR := mdsoc_4x2_l2 mdsoc_4x2_l8 mdsoc_4x2_l16 mdsoc_4x2_l32 mdsoc_2x2_mb0 mdsoc_4x2_mb0 mdsoc_4u
ISCAS := s9234 s35932 s38417 s38584
GATE := $(RTL_DESIGNS:%=$(NL)/%.net) $(NL)/picorv32.net $(CPU_DESIGNS:%=$(NL)/%.net) $(ISCAS:%=$(NL)/%.net)
WORD := $(RTL_DESIGNS:%=$(NL)/%_rtl.net) $(RTL_ONLY:%=$(NL)/%_rtl.net) $(CPU_DESIGNS:%=$(NL)/%_rtl.net) \
        $(MDSOC:%=$(NL)/%_rtl.net) $(MDSOC_VAR:%=$(NL)/%_rtl.net)
MDLIB = rtl/mdsoc_lib.v rtl/picorv32_rand.v $(PICO)
PICO := third_party/picorv32/picorv32.v

all: $(GATE) $(WORD)
gate: $(GATE)
rtl: $(WORD)

$(NL)/%.json: rtl/%.v $(TOOLS)/synth.sh
	$(TOOLS)/synth.sh $* $@ $<

$(NL)/%_rtl.json: rtl/%.v $(TOOLS)/synth_word.sh
	$(TOOLS)/synth_word.sh $* $@ $<

$(NL)/systolic%.json: rtl/systolic%.v rtl/systolic_array.v $(TOOLS)/synth.sh
	$(TOOLS)/synth.sh systolic$* $@ $< rtl/systolic_array.v

$(NL)/systolic%_rtl.json: rtl/systolic%.v rtl/systolic_array.v $(TOOLS)/synth_word.sh
	$(TOOLS)/synth_word.sh systolic$* $@ $< rtl/systolic_array.v

$(NL)/picorv32_rand_rtl.json: rtl/picorv32_rand.v $(PICO) $(TOOLS)/synth_word.sh
	$(TOOLS)/synth_word.sh picorv32_rand $@ rtl/picorv32_rand.v $(PICO)

$(NL)/picorv32_mc4_rtl.json: rtl/picorv32_mc4.v rtl/picorv32_rand.v $(PICO) $(TOOLS)/synth_word.sh
	$(TOOLS)/synth_word.sh picorv32_mc4 $@ rtl/picorv32_mc4.v rtl/picorv32_rand.v $(PICO)

$(NL)/picorv32_mc4.json: rtl/picorv32_mc4.v rtl/picorv32_rand.v $(PICO) $(TOOLS)/synth.sh
	$(TOOLS)/synth.sh picorv32_mc4 $@ rtl/picorv32_mc4.v rtl/picorv32_rand.v $(PICO)

# multi-die SoCs: rtl/mdsoc_<dies>x<cores>.v is generated
$(MDSOC:%=rtl/%.v): rtl/mdsoc_%.v: $(TOOLS)/gen_mdsoc.py
	python3 $(TOOLS)/gen_mdsoc.py $(subst x, ,$*) --out $@

rtl/mdsoc_4x2_l%.v: $(TOOLS)/gen_mdsoc.py
	python3 $(TOOLS)/gen_mdsoc.py 4 2 --lat $* --name mdsoc_4x2_l$* --out $@

rtl/mdsoc_4u.v: $(TOOLS)/gen_mdsoc.py
	python3 $(TOOLS)/gen_mdsoc.py 4 1,1,2,4 --name mdsoc_4u --out $@

rtl/mdsoc_%_mb0.v: $(TOOLS)/gen_mdsoc.py
	python3 $(TOOLS)/gen_mdsoc.py $(subst x, ,$*) --mbox-bits 0 --name mdsoc_$*_mb0 --out $@

$(NL)/mdsoc_%_rtl.json: rtl/mdsoc_%.v $(MDLIB) $(TOOLS)/synth_word.sh
	$(TOOLS)/synth_word.sh mdsoc_$* $@ $< $(MDLIB)

$(NL)/mdsoc_%.json: rtl/mdsoc_%.v $(MDLIB) $(TOOLS)/synth.sh
	$(TOOLS)/synth.sh mdsoc_$* $@ $< $(MDLIB)

$(NL)/%_rtl.net: $(NL)/%_rtl.json $(TOOLS)/yosys2wnet.py
	python3 $(TOOLS)/yosys2wnet.py $< $* $@

$(NL)/picorv32.json: third_party/picorv32/picorv32.v $(TOOLS)/synth.sh
	$(TOOLS)/synth.sh picorv32 $@ $<

$(NL)/picorv32_rand.json: rtl/picorv32_rand.v third_party/picorv32/picorv32.v $(TOOLS)/synth.sh
	$(TOOLS)/synth.sh picorv32_rand $@ rtl/picorv32_rand.v third_party/picorv32/picorv32.v

$(NL)/%.net: $(NL)/%.json $(TOOLS)/yosys2net.py
	python3 $(TOOLS)/yosys2net.py $< $* $@

$(NL)/%.net: third_party/iscas89/%.bench $(TOOLS)/bench2net.py
	python3 $(TOOLS)/bench2net.py $< $@

clean:
	rm -f $(NL)/*

.PRECIOUS: $(NL)/%.json
.PHONY: all gate rtl clean
