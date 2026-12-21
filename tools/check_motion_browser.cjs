// Run from this repo with Playwright installed or on NODE_PATH. Read-only browser contract check.
const {chromium} = require('playwright');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

async function main() {
    const browser = await chromium.launch({channel: 'msedge', args: ['--enable-unsafe-swiftshader', '--no-proxy-server']});
    try {
        const page = await browser.newPage();
        const errors = [];
        page.on('pageerror', e => errors.push(e.message));
        page.on('request', r => { if (r.method() !== 'GET') errors.push(r.method() + ' ' + r.url()); });
        // Expose only scene references inside this disposable test tab. The served files are untouched.
        await page.route('**/viewer.js', async route => {
            const response = await route.fetch();
            await route.fulfill({response, body: await response.text() + '\nwindow.testScene=scene;window.testXYZ=worldXYZ;'});
        });
        await page.goto(process.argv[2] || 'http://100.116.145.92:8818/?replay=1');
        await page.waitForFunction(() => !!window.testScene && !!document.querySelector('#motionFile')?.onchange);
        const files = process.argv.slice(3);
        if (!files.length) files.push(...['pit_solver', 'tc08_server', 'relay_endpoints'].map(name =>
            path.resolve(__dirname, '../results/pure_network', `motion_${name}_v1.json`)));
        for (const filename of files) {
            const file = path.resolve(filename);
            const name = path.basename(file);
            const data = JSON.parse(fs.readFileSync(file));
            await page.setInputFiles('#motionFile', file);
            await page.waitForFunction(d => {
                const info = document.querySelector('#motionInfo').textContent;
                return info.includes(d.name) && info.includes(d.source);
            }, {name: data.name, source: data.source}, {timeout: 60000});
            const result = await page.evaluate(rows => {
                const seek = document.querySelector('#seek');
                const seekTo = t => { seek.value = t; seek.dispatchEvent(new Event('input')); };
                const marker = window.testScene.children.find(x => x.renderOrder === 101);
                const line = window.testScene.children.find(x => x.isLineSegments && x.renderOrder === 100);
                let maxError = 0;
                for (const [i,s] of rows.entries()) {
                    seekTo(s.t);
                    for (let j=i+1; j<rows.length && rows[j].t===s.t; ++j) document.querySelector('#prevSample').click();
                    const hud = document.querySelector('#sample').textContent;
                    if (!marker.visible || !hud.includes(s.origin) || !hud.includes(s.state)) throw Error('sample ' + s.t);
                    const pos = window.testXYZ(marker.position);
                    maxError = Math.max(maxError, Math.hypot(...pos.map((v,i) => v - s.xyz[i])));
                }
                const gaps = rows.filter(s => s.break_before);
                for (const [i,s] of rows.entries()) {
                    if (!i || !s.break_before || s.t-rows[i-1].t<=1) continue;
                    seekTo(s.t - 1);
                    if (marker.visible) throw Error('bridged gap');
                }
                return {maxError, edges: line.visible ? line.geometry.attributes.position.count / 2 : 0, breaks: gaps.length};
            }, data.samples);
            console.log(name, data.samples.length, result);
            assert(result.maxError < 1e-6);
            assert.equal(result.edges, data.samples.length - 1 - result.breaks);
            if (data.duration_ms >= 1000) {
                await page.evaluate(() => {const seek=document.querySelector('#seek');seek.value=0;seek.dispatchEvent(new Event('input'));});
                await page.selectOption('#rate', '0.5');
                await page.evaluate(() => document.querySelector('#play').click());
                await page.waitForFunction(() => +document.querySelector('#seek').value > 0 && +document.querySelector('#seek').value < +document.querySelector('#seek').max);
                await page.evaluate(() => document.querySelector('#play').click());
                const t = await page.inputValue('#seek');
                await page.waitForTimeout(150);
                assert.equal(t, await page.inputValue('#seek'));
                console.log('paused at', t);
            }
        }
        assert.deepEqual(errors, []);
    } finally {
        await browser.close();
    }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
