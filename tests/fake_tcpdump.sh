#!/bin/bash
while IFS= read -r l; do echo "$l"; sleep 0.2; done < "$(dirname "$0")/tcpdump_sample.txt"
sleep 30
