The Linux headers of Blackmagic's DeckLink SDK (API 12.0) and its dispatch
file, unchanged, under the licence at the top of each file. `vpcap` is built
against them; at run time `DeckLinkAPIDispatch.cpp` loads `libDeckLinkAPI.so`,
which Blackmagic's Desktop Video driver package installs.
