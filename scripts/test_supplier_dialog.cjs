/* Supplier editing must survive desktop selection, scrolling and backdrop clicks.
   All supplier details are synthetic; these browser checks never contact a real app.
   MERIDIAN_DIALOG_ASSET_ROOT optionally selects a baseline checkout for before/after checks. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium, webkit } = require(process.env.MERIDIAN_PLAYWRIGHT_PATH || 'playwright');

const assetRoot = process.env.MERIDIAN_DIALOG_ASSET_ROOT || '.';
const supplierName = 'Draft supplier details to preserve';

function fixture(fluid) {
  return `<!doctype html><html><head><meta charset="utf-8"><title>Supplier dialog fixture</title>
    <link rel="icon" href="data:,"><link rel="stylesheet" href="/css/dialogs.css">
    ${fluid ? '<link rel="stylesheet" href="/css/fluid.css">' : ''}
    <style>
      body { font:16px sans-serif; }
      .app-dialog { max-width:640px; max-height:560px; scrollbar-gutter:stable; }
      .app-dialog__body { background:white; }
      label { display:block; margin:0 0 22px; }
      input:not([type=hidden]) { display:block; width:90%; padding:9px; }
      .supplier-editor-heading { display:flex; justify-content:space-between; }
      .supplier-editor-footer { display:flex; justify-content:flex-end; gap:18px; }
    </style>
    <script defer src="/js/page_lifecycle.js"></script>
    <script defer src="/js/dialogs.js"></script><script defer src="/js/suppliers.js"></script>
    ${fluid ? '<script defer src="/js/fluid.js"></script>' : ''}
    </head><body class="workspace-page"><main class="meridian-console">
    <button data-modal-open="supplier-editor">Reopen supplier</button>
    <button data-modal-open="ordinary-dialog">Open ordinary dialog</button>
    <dialog id="supplier-editor" class="app-dialog" data-dialog-backdrop="static" open aria-labelledby="supplier-title">
      <div class="app-dialog__body"><header class="supplier-editor-heading">
        <h2 id="supplier-title">Add Supplier</h2><a href="/suppliers/" data-dialog-close aria-label="Close supplier editor">Close</a>
      </header><form method="post" data-supplier-editor>
        <label>Supplier name<input name="name"></label>
        ${Array.from({ length:18 }, (_, index) => `<label>Detail ${index + 1}<input name="detail-${index}"></label>`).join('')}
        <input type="hidden" name="products-TOTAL_FORMS" value="0">
        <input type="hidden" name="products-INITIAL_FORMS" value="0">
        <div data-supplier-product-rows></div><template data-supplier-product-template></template>
        <span data-supplier-product-count></span><button type="button" data-add-supplier-product>Add product</button>
        <footer class="supplier-editor-footer"><a href="/suppliers/" data-dialog-close>Cancel</a><button type="submit">Create Supplier</button></footer>
      </form></div>
    </dialog>
    <dialog id="ordinary-dialog" class="app-dialog"><div class="app-dialog__body"><h2>Ordinary dialog</h2><button data-dialog-close>Close</button></div></dialog>
    </main></body></html>`;
}

async function assertDraft(page, action) {
  assert.equal(await page.locator('#supplier-editor').evaluate(dialog => dialog.open), true,
    `Supplier editor closed after ${action}`);
  assert.equal(await page.locator('[name="name"]').inputValue(), supplierName,
    `Supplier draft changed after ${action}`);
}

(async () => {
  let scenarios = 0;
  const webkitOptions = process.env.MERIDIAN_WEBKIT_EXECUTABLE ? { executablePath:process.env.MERIDIAN_WEBKIT_EXECUTABLE } : {};
  for (const [name, engine, options] of [['Chrome', chromium, { channel:'chrome' }], ['WebKit', webkit, webkitOptions]]) {
    const browser = await engine.launch({ ...options, headless:true });
    try {
      for (const fluid of [false, true]) {
        const errors = [];
        const page = await browser.newPage({ viewport:{ width:1440, height:900 } });
        page.on('pageerror', error => errors.push(error.message));
        await page.route('http://meridian.test/**', route => {
          const url = new URL(route.request().url());
          if (url.pathname.startsWith('/js/')) return route.fulfill({ contentType:'application/javascript',
            body:fs.readFileSync(path.join(assetRoot, 'static', url.pathname), 'utf8') });
          if (url.pathname.startsWith('/css/')) return route.fulfill({ contentType:'text/css',
            body:fs.readFileSync(path.join('static', url.pathname), 'utf8') });
          return route.fulfill({ contentType:'text/html', body:fixture(fluid) });
        });
        await page.goto('http://meridian.test/suppliers/?create=1');
        await page.waitForFunction(() => document.querySelector('#supplier-editor').matches(':modal'));
        await page.waitForTimeout(650); // Let the real opening animation finish before pointer geometry is measured.
        await page.locator('[name="name"]').fill(supplierName);
        await page.evaluate(() => {
          window.lastDialogClick = null;
          window.addEventListener('click', event => {
            window.lastDialogClick = { id:event.target.id, trusted:event.isTrusted };
          }, true);
        });

        // A real desktop selection drag ending outside produces a click retargeted to the dialog.
        const input = await page.locator('[name="name"]').boundingBox();
        const dialog = await page.locator('#supplier-editor').boundingBox();
        await page.mouse.move(input.x + input.width * .8, input.y + input.height / 2);
        await page.mouse.down();
        await page.mouse.move(dialog.x - 24, input.y + input.height / 2, { steps:12 });
        await page.mouse.up();
        await page.waitForTimeout(400);
        const click = await page.evaluate(() => window.lastDialogClick);
        assert.deepEqual(click, { id:'supplier-editor', trusted:true }, 'Selection drag must exercise the native dialog click target');
        await assertDraft(page, 'a text-selection drag ending on the backdrop'); scenarios++;

        // The dialog owns its scrollbar/gutter, so a click there also targets the dialog itself.
        const gutter = await page.locator('#supplier-editor').evaluate(element => {
          const box = element.getBoundingClientRect();
          return { x:box.right - 3, y:box.top + box.height / 2 };
        });
        await page.mouse.click(gutter.x, gutter.y);
        await page.waitForTimeout(400);
        await assertDraft(page, 'a scrollbar/gutter click'); scenarios++;

        await page.mouse.move(dialog.x + dialog.width / 2, dialog.y + dialog.height / 2);
        await page.mouse.wheel(0, 600);
        await page.waitForFunction(() => document.querySelector('#supplier-editor').scrollTop > 100);
        await assertDraft(page, 'scrolling through the long form'); scenarios++;

        await page.mouse.click(5, 5);
        await page.waitForTimeout(400);
        await assertDraft(page, 'a backdrop click'); scenarios++;

        await page.locator('#supplier-editor [aria-label="Close supplier editor"]').click();
        await page.waitForFunction(() => !document.querySelector('#supplier-editor').open); scenarios++;
        await page.locator('[data-modal-open="supplier-editor"]').click();
        await page.waitForTimeout(650);
        await assertDraft(page, 'deliberately reopening the editor');
        await page.locator('#supplier-editor footer [data-dialog-close]').click();
        await page.waitForFunction(() => !document.querySelector('#supplier-editor').open); scenarios++;

        await page.locator('[data-modal-open="ordinary-dialog"]').click();
        await page.waitForTimeout(650);
        await page.mouse.click(5, 5);
        await page.waitForFunction(() => !document.querySelector('#ordinary-dialog').open); scenarios++;
        assert.deepEqual(errors, [], `${name}, fluid ${fluid}: browser errors`);
        console.log(`${name}, fluid ${fluid ? 'on' : 'off'}: 7 supplier/dialog scenarios passed`);
        await page.close();
      }
    } finally { await browser.close(); }
  }
  console.log(`${scenarios} supplier/dialog scenarios passed`);
})().catch(error => { console.error(error); process.exitCode = 1; });
