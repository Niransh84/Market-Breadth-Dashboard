#!/bin/bash
# Screenshot each tab of rsi_dashboard_live.html and collect console errors.
cd /workspace/artifacts/rsi
F=file:///workspace/artifacts/rsi/rsi_dashboard_live.html
for t in QQQ LIQUID CRYPTO ETF FOCUS; do
  lc=$(echo $t | tr A-Z a-z)
  timeout 60 google-chrome --headless=new --no-sandbox --user-data-dir=/tmp/chrome-shot-profile --disable-gpu --hide-scrollbars \
    --enable-logging=stderr --v=0 --virtual-time-budget=8000 --window-size=1500,2600 \
    --screenshot=shots_live/$lc.png "$F?tab=$t" 2> /tmp/chrome_$lc.log >/dev/null
  echo "$t: $(grep -c 'CONSOLE' /tmp/chrome_$lc.log) console lines; errors:"; grep -i 'CONSOLE' /tmp/chrome_$lc.log | grep -iE 'error|uncaught' | head -5
done
ls -la shots_live
