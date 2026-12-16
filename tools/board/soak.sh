#!/bin/bash
# Board side of a soak (tools/board/soak_watch.sh runs it): the lock benchmark and the
# threads demo in a loop from ~/wpu/demo (make board-demo installs them), one line a step.
cd ~/wpu/demo || exit 1
i=0
while true; do
    i=$((i + 1))
    echo "$(date +%T) iter $i lockbench"
    bash lockbench.sh 1 2>&1 | grep -E "WRONG|^(heavy|light|pingpong) " | awk '{print "  " $0}' | cut -c1-120
    echo "$(date +%T) iter $i threads"
    ./threads.sh 2>&1 | grep -E "WAMR|WPU" | awk '{print "  " $0}' | cut -c1-100
done
