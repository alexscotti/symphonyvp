# Verification tools

They check the box's picture by numbers: a capture card records what goes
into the box and what comes out of it, and the two are compared.

| tool | where it runs | what it does |
|---|---|---|
| `vppattern.py` | anywhere with ffmpeg + libx265 | writes the moving test clips a player plays into the box, each with a `.json` that says what is in it |
| `vpcap/` | the capture PC (Linux, a Blackmagic DeckLink card, Blackmagic's Desktop Video driver) | records one or more of the card's inputs at once, exactly as the card hands the frames over, with the card's clock and the HDR metadata of every frame |
| `vpcheck.py` | wherever the recording is | measures a recording: frames lost or repeated, latency, bypass exactness, patch levels and the frame a curve moved on |
| `vpframe.py`, `vpcapture.py` | | what the others share: the frame stamp, PQ, the raw frame layouts, the recording's reader |

Every frame of a clip carries a stamp: a 16-bit frame counter and a scene id
as big flat blocks in the middle of the picture, with a CRC. It reads the same
after tone mapping, scaling and compression, which is how a frame out of the
box is matched with the same frame going in.

## Building vpcap

    cmake -S vpcap -B build && cmake --build build

It needs a C++17 compiler and CMake. The DeckLink SDK's headers are in
`vpcap/decklink/`. At run time it needs `libDeckLinkAPI.so`, which Desktop
Video installs.

    build/vpcap list
    build/vpcap capture -d 0,1 -o /tmp/run1 -n 240

## A run by hand

    vppattern.py cuts -o cuts.mkv                 # play this into the box
    vpcap capture -d 0,1 -o run -n 480            # input 0: into the box, input 1: out of it
    vpcheck.py frames  run --input 1
    vpcheck.py latency run --ref 0 --out 1
    vpcheck.py patches run --input 1 --clip cuts.json --no-levels

## Not yet proven

`vpcap` has been compiled and run only without a card. What the card gives
(formats per mode, HDR metadata per frame, whether its EDID can be set, whether
its inputs share one clock) is still to be seen on one. 12-bit RGB (`R12B`) is
recorded but not yet read by `vpcapture.py`. The card has no 12-bit YCbCr
format: 12-bit 4:2:2 is recorded as 10-bit `v210`.
