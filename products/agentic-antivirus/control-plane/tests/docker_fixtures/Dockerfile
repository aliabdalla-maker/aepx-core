# Built FROM SCRATCH on purpose: this test's whole point is to exercise Docker's real
# embedded DNS / network-alias behaviour for the AAV/BAM co-host topology without
# depending on any external registry being reachable (CI runners and some sandboxes
# restrict registry egress; "scratch" needs no pull at all).
FROM scratch
COPY nettest_tool /nettest_tool
ENTRYPOINT ["/nettest_tool"]
