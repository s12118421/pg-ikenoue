// 4象限ボードの各ステップを 1920x1080 の透過PNGに書き出す。
// 使い方: node render_overlays.cjs <board.json> <出力フォルダ>
// board.json は quadrant-board.html の状態と同じ形（title/top/bottom/left/right/q/hi/order/lay/bg）。
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

(async () => {
  const [cfgPath, outDir] = process.argv.slice(2);
  if (!cfgPath || !outDir) { console.error('usage: node render_overlays.cjs <board.json> <outdir>'); process.exit(2); }
  const cfg = JSON.parse(fs.readFileSync(cfgPath, 'utf8'));
  fs.mkdirSync(outDir, { recursive: true });
  const html = path.resolve(__dirname, '../tools/quadrant-board.html');
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.goto('file://' + html);
  await page.waitForFunction(() => window.quadrantBoard);
  const n = await page.evaluate((c) => {
    window.quadrantBoard.set({ bg: 'clear', lay: 'right', ...c, step: 0 });
    return window.quadrantBoard.maxStep();
  }, cfg);
  for (let s = 0; s <= n; s++) {
    const url = await page.evaluate((st) => window.quadrantBoard.png(st), s);
    fs.writeFileSync(path.join(outDir, `step${s}.png`), Buffer.from(url.split(',')[1], 'base64'));
  }
  console.log(JSON.stringify({ steps: n + 1 }));
  await browser.close();
})();
