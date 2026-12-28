import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const templatePath = path.join(repoRoot, 'payroll_engine', 'templates', 'payroll_confirm.html');

function escapeHtml(value) {
    return String(value).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

class FakeClassList {
    constructor() {
        this.values = new Set();
    }
    add(...names) {
        names.forEach((name) => this.values.add(name));
    }
    remove(...names) {
        names.forEach((name) => this.values.delete(name));
    }
    contains(name) {
        return this.values.has(name);
    }
    toggle(name) {
        if (this.values.has(name)) this.values.delete(name);
        else this.values.add(name);
    }
}

class FakeElement {
    constructor(tag = 'div', id = '') {
        this.tagName = tag.toUpperCase();
        this.id = id;
        this._textContent = '';
        this._innerHTML = '';
        this.children = [];
        this.style = {};
        this.dataset = {};
        this.classList = new FakeClassList();
        this.hidden = false;
        this.disabled = false;
        this.removed = false;
        this.value = '';
        this.listeners = {};
        this._submitButton = null;
        this._closest = null;
    }
    get textContent() {
        return this._textContent;
    }
    set textContent(value) {
        this._textContent = value === null || value === undefined ? '' : String(value);
        this._innerHTML = escapeHtml(this._textContent);
    }
    get innerHTML() {
        return this._innerHTML;
    }
    set innerHTML(value) {
        this._innerHTML = value === null || value === undefined ? '' : String(value);
        this._textContent = this._innerHTML;
    }
    addEventListener(type, handler) {
        if (!this.listeners[type]) this.listeners[type] = [];
        this.listeners[type].push(handler);
    }
    appendChild(child) {
        this.children.push(child);
        return child;
    }
    replaceChildren(...nodes) {
        this.children = nodes;
    }
    querySelector(selector) {
        if (selector === 'button[type="submit"]') {
            if (!this._submitButton) {
                this._submitButton = new FakeElement('button');
                this._submitButton.textContent = 'Approve payroll';
            }
            return this._submitButton;
        }
        return null;
    }
    querySelectorAll() {
        return [];
    }
    closest() {
        return this._closest;
    }
    remove() {
        this.removed = true;
    }
    removeAttribute(name) {
        delete this[name];
    }
    checkValidity() {
        return true;
    }
    reportValidity() {}
    scrollIntoView() {}
    focus() {}
}

function confirmHarness() {
    const form = new FakeElement('form', 'approve-form');
    form.action = '/payroll/approve';
    form.runId = '201';
    const card = new FakeElement('div');
    form._closest = card;
    form.querySelector('button[type="submit"]');
    const outcome = new FakeElement('div', 'approval-outcome');
    outcome.hidden = true;
    const document = {
        getElementById(id) {
            if (id === 'approve-form') return form;
            if (id === 'approval-outcome') return outcome;
            return new FakeElement('div', id);
        },
        createElement: (tag) => new FakeElement(tag),
        querySelector: () => null,
        querySelectorAll: () => [],
    };

    let nextPayload = null;
    class FakeFormData {
        constructor(target) {
            this.target = target;
        }
        get(name) {
            return name === 'run_id' ? this.target.runId || null : null;
        }
    }
    const context = {
        document,
        window: { location: { assign() {} }, setTimeout, clearTimeout, scrollTo() {} },
        FormData: FakeFormData,
        fetch: async () => ({
            ok: true,
            status: 409,
            headers: { get: () => 'application/json' },
            json: async () => nextPayload,
        }),
        setTimeout,
        clearTimeout,
        console,
    };
    vm.createContext(context);
    const source = fs.readFileSync(templatePath, 'utf8');
    const match = source.match(/<script[^>]*>([\s\S]*?)<\/script>/);
    assert.ok(match, 'payroll_confirm.html must contain an inline script');
    const script = match[1]
        .replace(/\{\{\s*total_net\s*\}\}/g, '1000.00')
        .replace(/\{\{\s*employee_count\s*\}\}/g, '1');
    vm.runInContext(script, context, { filename: 'payroll_confirm.html' });
    const submitHandler = form.listeners.submit?.[0];
    assert.equal(typeof submitHandler, 'function', 'confirmation script must register a submit handler');
    return {
        form,
        outcome,
        polish(payload) {
            nextPayload = payload;
        },
        async submit() {
            await submitHandler({ preventDefault() {} });
        },
    };
}

test('confirmation JS shows the monthly worksheet button when worksheet_url is present', async () => {
    const harness = confirmHarness();
    harness.polish({
        ok: false,
        outcome: 'failed',
        rejected: true,
        worksheet_url: '/payroll/spreadsheet',
        message: 'CSV payroll approval is refused: approved sick leave for SICK-001 was approved after the payroll file was uploaded.',
    });

    await harness.submit();

    assert.equal(harness.outcome.hidden, false);
    assert.match(harness.outcome.className, /alert-danger/);
    assert.match(harness.outcome.innerHTML, /id="approval-worksheet-link"/);
    assert.match(harness.outcome.innerHTML, /href="\/payroll\/spreadsheet"/);
    assert.match(harness.outcome.innerHTML, /Open the monthly worksheet/);
    assert.doesNotMatch(harness.outcome.innerHTML, /approval-upload-link/);
    assert.doesNotMatch(harness.outcome.innerHTML, /upload the payroll again/i);
    assert.equal(harness.form.hidden, true);
    assert.equal(harness.form._closest.hidden, true);
});

test('confirmation JS keeps the upload button for eligibility rejections without worksheet_url', async () => {
    const harness = confirmHarness();
    harness.polish({
        ok: false,
        outcome: 'failed',
        rejected: true,
        upload_url: '/payroll',
        message: 'Payroll approval is blocked because an employee is no longer eligible. This payroll run was rejected.',
    });

    await harness.submit();

    assert.match(harness.outcome.innerHTML, /id="approval-upload-link"/);
    assert.match(harness.outcome.innerHTML, /href="\/payroll"/);
    assert.match(harness.outcome.innerHTML, /Upload the payroll again/);
    assert.doesNotMatch(harness.outcome.innerHTML, /approval-worksheet-link/);
    assert.equal(harness.form.hidden, true);
});
