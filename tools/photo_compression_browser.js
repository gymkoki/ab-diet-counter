// 食事写真の「端末での縮小・圧縮」を、アプリ本体（templates/index.html）の compressImage() そのもので
// 実際のブラウザ（Chromium）に実行させ、旧設定と新設定の出力を保存する。
// tools/photo_compression_check.py から呼ばれる（単体でも動く）。
//
//   node tools/photo_compression_browser.js <写真のフォルダ> <出力フォルダ>
//
// 出力：<出力フォルダ>/<元のファイル名>.<variant>.jpg（variant = old / new）と manifest.json
// ※ 会員の写真を使うときは、リポジトリの外のフォルダを指定すること（リポジトリは公開）。
const fs = require('fs');
const path = require('path');
const { chromium } = require('playwright');

const VARIANTS = {
  old: { maxSide: 1568, quality: 0.85 },   // 2026-12-16 まで
  new: null,                               // index.html の現在の値（UPLOAD_MAX_SIDE / UPLOAD_JPEG_QUALITY）
};

function extractCompressImage(html) {
  const m = html.match(/const UPLOAD_MAX_SIDE = (\d+);\s*\nconst UPLOAD_JPEG_QUALITY = ([\d.]+);\s*\nfunction compressImage\(file\) \{[\s\S]*?\n\}\n/);
  if (!m) throw new Error('index.html から compressImage() を見つけられませんでした');
  return { src: m[0], maxSide: Number(m[1]), quality: Number(m[2]) };
}

(async () => {
  const [inDir, outDir] = process.argv.slice(2);
  if (!inDir || !outDir) { console.error('usage: node photo_compression_browser.js <in> <out>'); process.exit(2); }
  fs.mkdirSync(outDir, { recursive: true });
  const html = fs.readFileSync(path.join(__dirname, '..', 'templates', 'index.html'), 'utf8');
  const cur = extractCompressImage(html);
  VARIANTS.new = { maxSide: cur.maxSide, quality: cur.quality };

  const photos = fs.readdirSync(inDir).filter(f => /\.(jpe?g|png|webp)$/i.test(f)).sort();
  const browser = await chromium.launch();
  const page = await browser.newPage();
  await page.setContent('<html><body></body></html>');
  const manifest = { variants: VARIANTS, photos: [] };
  for (const name of photos) {
    const buf = fs.readFileSync(path.join(inDir, name));
    const mime = /\.png$/i.test(name) ? 'image/png' : /\.webp$/i.test(name) ? 'image/webp' : 'image/jpeg';
    const entry = { name, original_bytes: buf.length, out: {} };
    for (const [variant, cfg] of Object.entries(VARIANTS)) {
      // アプリと同じ関数を、定数だけ差し替えて実行する
      const src = cur.src
        .replace(/const UPLOAD_MAX_SIDE = \d+;/, `const UPLOAD_MAX_SIDE = ${cfg.maxSide};`)
        .replace(/const UPLOAD_JPEG_QUALITY = [\d.]+;/, `const UPLOAD_JPEG_QUALITY = ${cfg.quality};`);
      const res = await page.evaluate(async ({ src, b64, mime, name }) => {
        const fn = new Function(`${src}; return compressImage;`)();
        const bin = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
        const file = new File([bin], name, { type: mime });
        const out = await fn(file);
        const ab = new Uint8Array(await out.arrayBuffer());
        let s = ''; for (let i = 0; i < ab.length; i += 0x8000) s += String.fromCharCode(...ab.subarray(i, i + 0x8000));
        return btoa(s);
      }, { src, b64: buf.toString('base64'), mime, name });
      const outName = `${name}.${variant}.jpg`;   // 元の拡張子も残す（meal.jpg と meal.png を取り違えない）
      const outBuf = Buffer.from(res, 'base64');
      fs.writeFileSync(path.join(outDir, outName), outBuf);
      entry.out[variant] = { file: outName, bytes: outBuf.length };
    }
    manifest.photos.push(entry);
    console.error(`  ${name}: old ${entry.out.old.bytes} B / new ${entry.out.new.bytes} B`);
  }
  await browser.close();
  fs.writeFileSync(path.join(outDir, 'manifest.json'), JSON.stringify(manifest, null, 2));
})().catch(e => { console.error(e); process.exit(1); });
