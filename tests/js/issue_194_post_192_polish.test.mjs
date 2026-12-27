import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const templatesDir = path.join(repoRoot, 'payroll_engine', 'templates');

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
        this.files = [];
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

function makeDocument(options = {}) {
    const elements = new Map();
    const getElement = (id) => {
        if (!elements.has(id)) elements.set(id, new FakeElement('div', id));
        return elements.get(id);
    };
    const csrf = new FakeElement('input');
    csrf.value = 'synthetic-csrf';
    const document = {
        getElementById: getElement,
        createElement: (tag) => new FakeElement(tag),
        querySelector(selector) {
            if (options.csrf && String(selector).includes('csrf_token')) return csrf;
            if (options.approveForm && selector === '#approve-form') return options.approveForm;
            return null;
        },
        querySelectorAll() {
            return [];
        },
    };
    return { document, getElement };
}

function extractInlineScript(templateName) {
    const source = fs.readFileSync(path.join(templatesDir, templateName), 'utf8');
    const match = source.match(/<script[^>]*>([\s\S]*?)<\/script>/);
    assert.ok(match, `${templateName} must contain an inline script`);
    return match[1];
}

function confirmHarness() {
    const form = new FakeElement('form', 'approve-form');
    form.action = '/payroll/approve';
    form.runId = '194';
    const card = new FakeElement('div');
    form._closest = card;
    const button = form.querySelector('button[type="submit"]');
    const outcome = new FakeElement('div', 'approval-outcome');
    outcome.hidden = true;
    const { document } = makeDocument();
    document.getElementById = (id) => {
        if (id === 'approve-form') return form;
        if (id === 'approval-outcome') return outcome;
        return new FakeElement('div', id);
    };

    const fetchCalls = [];
    let nextPayload = null;
    class FakeFormData {
        constructor(target) {
            this.target = target;
        }
        get(name) {
            return name === 'run_id' ? this.target.runId || null : null;
        }
    }
    const location = {
        assigned: [],
        assign(url) {
            this.assigned.push(url);
        },
    };
    const windowObj = {
        location,
        setTimeout,
        clearTimeout,
        scrollTo() {},
    };
    const context = {
        document,
        window: windowObj,
        FormData: FakeFormData,
        fetch: async (url, init) => {
            fetchCalls.push({ url, init });
            return {
                ok: true,
                status: 422,
                headers: { get: () => 'application/json' },
                json: async () => nextPayload,
            };
        },
        setTimeout,
        clearTimeout,
        console,
    };
    vm.createContext(context);
    const script = extractInlineScript('payroll_confirm.html')
        .replace(/\{\{\s*total_net\s*\}\}/g, '1000.00')
        .replace(/\{\{\s*employee_count\s*\}\}/g, '1');
    vm.runInContext(script, context, { filename: 'payroll_confirm.html' });
    const submitHandler = form.listeners.submit?.[0];
    assert.equal(typeof submitHandler, 'function', 'confirmation script must register a submit handler');
    return {
        form,
        card,
        button,
        outcome,
        polish(payload) {
            nextPayload = payload;
        },
        async submit() {
            await submitHandler({ preventDefault() {} });
        },
    };
}

test('confirmation JS hides the approval form and shows an upload link after an eligibility rejection', async () => {
    const harness = confirmHarness();
    harness.polish({
        ok: false,
        outcome: 'failed',
        rejected: true,
        upload_url: '/payroll',
        message: 'Payroll approval is blocked because an employee is no longer eligible. This payroll run was rejected.',
    });

    await harness.submit();

    assert.equal(harness.outcome.hidden, false);
    assert.match(harness.outcome.className, /alert-danger/);
    assert.match(harness.outcome.innerHTML, /upload the payroll again/i);
    assert.match(harness.outcome.innerHTML, /href="\/payroll"/);
    assert.ok(
        harness.form.hidden === true || harness.form.removed === true || harness.form.style.display === 'none',
        'approval form must be hidden or removed after an eligibility rejection'
    );
    assert.ok(harness.card.hidden === true || harness.card.style.display === 'none' || harness.form.removed === true);
});

test('confirmation JS keeps the form for wrong-password and missing-confirmation failures', async () => {
    for (const payload of [
        { ok: false, outcome: 'failed', message: 'Incorrect password. Approval cancelled.' },
        {
            ok: false,
            outcome: 'failed',
            message: 'Approval stopped: 1 employee(s) have no TIN. Tick the confirmation to proceed.',
        },
    ]) {
        const harness = confirmHarness();
        harness.polish(payload);
        await harness.submit();

        assert.equal(harness.form.hidden, false);
        assert.equal(harness.form.removed, false);
        assert.notEqual(harness.form.style.display, 'none');
        assert.equal(harness.button.disabled, false);
        assert.match(harness.outcome.innerHTML, new RegExp(payload.message.slice(0, 16)));
        assert.doesNotMatch(harness.outcome.innerHTML, /upload payroll again/i);
    }
});

function uploadHarness() {
    const { document, getElement } = makeDocument({ csrf: true });
    const previewExcluded = {
        name: 'Synthetic <Meron>',
        employee_id: 'MOVE-194',
        reason:
            '<img src=x onerror=alert(1)> Synthetic Meron (MOVE-194) starts 2027-01-10, after the pay period ends 2026-12-31.',
    };
    const validationExcluded = {
        name: 'Synthetic <Later>',
        employee_id: 'LATE-194',
        reason:
            '<b>Synthetic Later</b> (LATE-194) starts 2027-01-11, after the pay period ends 2026-12-31.',
    };
    const lastRunPayload = {
        ok: true,
        run_reference: 'SYN-194',
        period: '2026-12',
        employees: [],
        excluded_employees: [previewExcluded],
        totals: { gross: 0, tax: 0, pension: 0, net: 0 },
        preview_token: 'preview-token-194',
    };
    const validatePayload = {
        ok: true,
        run_id: 194,
        excluded_employees: [validationExcluded],
        validation: [],
        summary: { total: 0, blocks: 0, flags: 0, warns: 0 },
    };
    const fetchCalls = [];
    const context = {
        document,
        console,
        setTimeout,
        clearTimeout,
        URLSearchParams,
        location: { href: '' },
        scrollTo() {},
        fetch: async (url, init) => {
            fetchCalls.push({ url, init });
            const payload = String(url).includes('validate') ? validatePayload : lastRunPayload;
            return { ok: true, status: 200, json: async () => payload };
        },
    };
    // In a browser `window` is the global object, so template helpers assigned
    // to window.goToStep are visible as bare identifiers in other handlers.
    context.window = context;
    vm.createContext(context);
    const script = extractInlineScript('payroll_upload.html')
        .replace(/\{\{\s*url_for\([^)]*\)\s*\}\}/g, (match) => {
            if (match.includes('api_preview')) return '/payroll/api/preview';
            if (match.includes('api_last_run')) return '/payroll/api/last-run';
            if (match.includes('api_validate')) return '/payroll/api/validate';
            return '/payroll/unknown';
        })
        .replace(/\{\{\s*_\(['"]loading_payroll['"]\)\|tojson\s*\}\}/g, '"Loading payroll"')
        .replace(/\{\{\s*_\(['"]load_last_payroll['"]\)\|tojson\s*\}\}/g, '"Load last payroll"');
    vm.runInContext(script, context, { filename: 'payroll_upload.html' });
    const settle = async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
        await new Promise((resolve) => setTimeout(resolve, 0));
    };
    return {
        windowObj: context,
        getElement,
        previewExcluded,
        validationExcluded,
        settle,
        fetchCalls,
    };
}

test('upload JS builds both excluded lists from the reason once with HTML escaping', async () => {
    const harness = uploadHarness();

    harness.windowObj.loadLastPayroll();
    await harness.settle();

    const previewList = harness.getElement('pv-excluded-list');
    assert.equal(previewList.children.length, 1);
    assert.equal(previewList.children[0].innerHTML, escapeHtml(harness.previewExcluded.reason));
    assert.doesNotMatch(previewList.children[0].innerHTML, /<img/i);
    assert.doesNotMatch(previewList.children[0].innerHTML, /^<strong>/);

    harness.windowObj.runValidation();
    await harness.settle();

    const validationList = harness.getElement('vr-excluded-list');
    assert.equal(validationList.children.length, 2);
    assert.equal(validationList.children[0].innerHTML, escapeHtml(harness.previewExcluded.reason));
    assert.equal(validationList.children[1].innerHTML, escapeHtml(harness.validationExcluded.reason));
    for (const item of validationList.children) {
        assert.doesNotMatch(item.innerHTML, /<b>|<img/i);
        assert.doesNotMatch(item.innerHTML, /^<strong>/);
    }
});
