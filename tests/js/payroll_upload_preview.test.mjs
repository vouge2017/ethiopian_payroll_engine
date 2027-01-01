import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const templatePath = path.join(repoRoot, 'payroll_engine', 'templates', 'payroll_upload.html');
const template = fs.readFileSync(templatePath, 'utf8');

function extractInlineScript(html) {
    const match = html.match(/<script[^>]*>([\s\S]*?)<\/script>/);
    assert.ok(match, 'payroll_upload.html must contain an inline script');
    return match[1]
        .replace(/\{\{\s*url_for\([^)]*\)\s*\}\}/g, '/payroll/api/preview')
        .replace(/\{\{\s*_[^}]*\|tojson\s*\}\}/g, JSON.stringify('stub'))
        .replace(/\}\)\(\);\s*$/, 'window.__renderPreview = renderPreview;\n})();');
}

function makeElement(tag = 'div') {
    return {
        tagName: tag.toUpperCase(),
        textContent: '',
        innerHTML: '',
        value: '',
        className: '',
        disabled: false,
        files: [],
        style: {},
        children: [],
        classList: {
            add() {},
            remove() {},
            toggle() {},
        },
        addEventListener() {},
        appendChild(child) {
            this.children.push(child);
            return child;
        },
        click() {},
    };
}

function createHarness() {
    const elements = new Map();
    const getElement = (id) => {
        if (!elements.has(id)) elements.set(id, makeElement());
        return elements.get(id);
    };

    const document = {
        getElementById: getElement,
        createElement: (tag) => makeElement(tag),
        querySelector() {
            return null;
        },
        querySelectorAll() {
            return [];
        },
    };

    const context = {
        document,
        window: {},
        console,
        fetch() {
            throw new Error('fetch is not expected in renderPreview tests');
        },
    };
    vm.createContext(context);
    vm.runInContext(extractInlineScript(template), context, { filename: templatePath });

    return {
        getElement,
        renderPreview(data) {
            context.window.__renderPreview(data);
        },
    };
}

function previewData(totals) {
    return {
        employee_count: 1,
        filename: 'synthetic.csv',
        totals,
        employees: [],
        warnings: [],
        excluded_employees: [],
        row_errors: [],
    };
}

test('renderPreview adds string tax and pension totals as numbers', () => {
    const harness = createHarness();
    harness.renderPreview(
        previewData({
            gross: '5000.00',
            tax: '3300.00',
            pension: '1400.00',
            net: '300.00',
        })
    );

    assert.equal(harness.getElement('pv-gross').textContent, 'ETB 5,000.00');
    assert.equal(harness.getElement('pv-deductions').textContent, 'ETB 4,700.00');
    assert.equal(harness.getElement('pv-net').textContent, 'ETB 300.00');
});

test('renderPreview adds cent string totals without string concatenation', () => {
    const harness = createHarness();
    harness.renderPreview(
        previewData({
            gross: '1.00',
            tax: '0.10',
            pension: '0.20',
            net: '0.70',
        })
    );

    assert.equal(harness.getElement('pv-deductions').textContent, 'ETB 0.30');
});

test('renderPreview shows the dash when gross totals are zero or missing', () => {
    const zeroHarness = createHarness();
    zeroHarness.renderPreview(
        previewData({
            gross: '0.00',
            tax: '3300.00',
            pension: '1400.00',
            net: '0.00',
        })
    );
    assert.equal(zeroHarness.getElement('pv-gross').textContent, '—');
    assert.equal(zeroHarness.getElement('pv-deductions').textContent, '—');
    assert.equal(zeroHarness.getElement('pv-net').textContent, '—');

    const missingHarness = createHarness();
    missingHarness.renderPreview(
        previewData({
            tax: '3300.00',
            pension: '1400.00',
            net: '0.00',
        })
    );
    assert.equal(missingHarness.getElement('pv-gross').textContent, '—');
    assert.equal(missingHarness.getElement('pv-deductions').textContent, '—');
    assert.equal(missingHarness.getElement('pv-net').textContent, '—');
});
