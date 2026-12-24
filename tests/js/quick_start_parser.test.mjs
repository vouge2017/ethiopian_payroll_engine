import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..');
const templatePath = path.join(repoRoot, 'payroll_engine', 'templates', 'quick_start.html');
const template = fs.readFileSync(templatePath, 'utf8');

function extractInlineScript(html) {
    const match = html.match(/<script[^>]*>([\s\S]*?)<\/script>/);
    assert.ok(match, 'quick_start.html must contain an inline script');
    return match[1]
        .replace(/\{\{\s*url_for\([^)]*\)\s*\}\}/g, '/quick-start/import')
        .replace(/\{\{\s*csrf_token\(\)\s*\}\}/g, 'test-csrf-token');
}

function makeElement(tag = 'div') {
    return {
        tagName: tag.toUpperCase(),
        textContent: '',
        innerHTML: '',
        value: '',
        checked: false,
        disabled: false,
        files: [],
        style: {},
        children: [],
        href: '',
        classList: {
            add() {},
            remove() {},
            toggle() {},
        },
        appendChild(child) {
            this.children.push(child);
            return child;
        },
        replaceChildren(...nodes) {
            this.children = nodes;
        },
        querySelector() {
            return makeElement('span');
        },
        scrollIntoView() {},
        focus() {},
        addEventListener() {},
    };
}

function createHarness(options = {}) {
    const elements = new Map();
    const alerts = [];
    const fetchCalls = [];
    let fetchResponse = options.fetchResponse || { status: 'ok', imported: 0, skipped: 0 };

    const getElement = (id) => {
        if (!elements.has(id)) elements.set(id, makeElement());
        return elements.get(id);
    };

    getElement('paste-data').value = options.textareaValue || '';
    getElement('salary_password').value = 'Test1234!';
    getElement('salary_reason').value = 'other';
    getElement('salary_note').value = 'Initial import';
    getElement('sep-tab').value = '\t';
    getElement('sep-tab').checked = true;
    getElement('sep-comma').value = ',';
    getElement('sep-comma').checked = false;
    getElement('csv-upload').files = [];

    const document = {
        getElementById: getElement,
        createElement: (tag) => makeElement(tag),
        querySelector(selector) {
            if (selector.includes('separator')) {
                return getElement('sep-comma').checked ? getElement('sep-comma') : getElement('sep-tab');
            }
            return null;
        },
        querySelectorAll() {
            return [];
        },
    };

    class MockFileReader {
        readAsText(file) {
            this.result = file.content;
            if (typeof this.onload === 'function') {
                this.onload({ target: this });
            }
        }
    }

    const context = {
        document,
        window: {},
        console,
        alert(message) {
            alerts.push(String(message));
        },
        fetch: async (url, init) => {
            fetchCalls.push({ url, init });
            const payload = typeof fetchResponse === 'function' ? fetchResponse(url, init) : fetchResponse;
            return { ok: true, status: 200, json: async () => payload };
        },
        FileReader: MockFileReader,
        setTimeout,
        clearTimeout,
    };
    vm.createContext(context);
    vm.runInContext(extractInlineScript(template), context, { filename: templatePath });

    return {
        alerts,
        fetchCalls,
        getElement,
        run(code) {
            return vm.runInContext(code, context);
        },
        setFetchResponse(value) {
            fetchResponse = value;
        },
    };
}

function readJson(run, expression) {
    return JSON.parse(run(`JSON.stringify(${expression})`));
}

test('parseDelimitedRows handles BOM, CRLF, quoted fields, and quoted comma salaries', () => {
    const harness = createHarness();
    const csv =
        '\ufeffFull Name,Mobile,"Basic Salary"\r\n' +
        '"Abebe, Kebede",0911234567,"12,000"\r\n' +
        '"Tigist ""T"" Hailu",0922345678,"12,000.50"\r\n';
    const rows = readJson(harness.run, `parseDelimitedRows(${JSON.stringify(csv)}, ',')`);

    assert.deepEqual(rows, [
        ['Full Name', 'Mobile', 'Basic Salary'],
        ['Abebe, Kebede', '0911234567', '12,000'],
        ['Tigist "T" Hailu', '0922345678', '12,000.50'],
    ]);
});

test('uploaded CRLF/BOM CSV files detect header aliases and normalize comma salaries', () => {
    const harness = createHarness();
    const csv =
        '\ufeffFull Name,Mobile,Basic Salary\r\n' +
        '"Abebe, Kebede",0911234567,"12,000"\r\n' +
        '"Tigist ""T"" Hailu",0922345678,"12,000.50"\r\n';
    harness.getElement('csv-upload').files = [{ name: 'employees.csv', content: csv }];

    harness.run('parseData()');

    assert.equal(harness.getElement('sep-comma').checked, true);
    const employees = readJson(harness.run, 'parsedEmployees');
    assert.deepEqual(employees, [
        { name: 'Abebe, Kebede', phone: '0911234567', salary: '12000' },
        { name: 'Tigist "T" Hailu', phone: '0922345678', salary: '12000.50' },
    ]);
    assert.equal(harness.getElement('preview-errors').style.display, 'none');
    assert.equal(harness.getElement('preview-body').children.length, 2);
    assert.equal(harness.getElement('preview-body').children[0].children[3].textContent, '12000');
    assert.equal(harness.getElement('preview-body').children[1].children[3].textContent, '12000.50');
});

test('mixed valid and invalid rows keep every row and show all preview errors', () => {
    const harness = createHarness();
    harness.getElement('sep-comma').checked = true;
    const csv =
        'Name,Phone,Salary\n' +
        'Valid One,0911234567,"12,000"\n' +
        'Bad Salary,0922345678,"12,abc"\n' +
        ',0933456789,8000\n' +
        'Negative Salary,0944567890,"-12,000"\n';

    harness.run(`parseDataFromText(${JSON.stringify(csv)})`);

    const employees = readJson(harness.run, 'parsedEmployees');
    assert.equal(employees.length, 4);
    assert.deepEqual(employees[0], { name: 'Valid One', phone: '0911234567', salary: '12000' });
    assert.equal(employees[1].salary, '12abc');
    assert.equal(employees[2].name, '');

    assert.equal(harness.getElement('preview-errors').style.display, 'block');
    const errors = harness.getElement('error-list').children.map((item) => item.textContent);
    assert.equal(errors.length, 3);
    assert.ok(errors.some((message) => message.includes('"12abc" is not a number')));
    assert.ok(errors.some((message) => message.includes('Name is required')));
    assert.ok(errors.some((message) => message.includes('-12000 is negative')));
    assert.match(harness.getElement('preview-subtitle').textContent, /4 row\(s\) loaded, but 3 issue\(s\)/);
});

test('skip_bad_rows flow posts normalized rows and renders honest imported/skipped counts', async () => {
    const harness = createHarness({
        fetchResponse: {
            status: 'ok',
            imported: 1,
            skipped: 2,
            total_errors: 2,
            errors: [
                'Row 2, salary: "12abc" is not a number.',
                'Row 3, name: Name is required.',
            ],
            row_errors: [
                { row: 2, column: 'salary', message: 'not a number' },
                { row: 3, column: 'name', message: 'Name is required' },
            ],
            warnings: [],
            total_warnings: 0,
            total_basic_salary: '12000.00',
            redirect_url: '/quick-start/check?imported=EMP001',
        },
    });
    harness.getElement('sep-comma').checked = true;
    const csv =
        'Name,Phone,Salary\n' +
        'Valid One,0911234567,"12,000"\n' +
        'Bad Salary,0922345678,"12,abc"\n' +
        ',0933456789,8000\n';

    harness.run(`parseDataFromText(${JSON.stringify(csv)})`);
    await harness.run('importEmployees(true)');

    assert.equal(harness.alerts.length, 0);
    assert.equal(harness.fetchCalls.length, 1);
    const { url, init } = harness.fetchCalls[0];
    assert.equal(url, '/quick-start/import');
    assert.equal(init.method, 'POST');
    assert.equal(init.headers['Content-Type'], 'application/json');
    assert.equal(init.headers['X-CSRFToken'], 'test-csrf-token');
    const body = JSON.parse(init.body);
    assert.equal(body.skip_bad_rows, true);
    assert.equal(body.salary_reason, 'other');
    assert.equal(body.salary_note, 'Initial import');
    assert.deepEqual(body.employees, [
        { name: 'Valid One', phone: '0911234567', salary: '12000' },
        { name: 'Bad Salary', phone: '0922345678', salary: '12abc' },
        { name: '', phone: '0933456789', salary: '8000' },
    ]);

    assert.equal(harness.getElement('step-2').style.display, 'none');
    assert.equal(harness.getElement('step-3').style.display, 'block');
    assert.equal(harness.getElement('import-summary').textContent, '1 imported, 2 skipped. Total basic salary: ETB 12000.00. You can now run payroll.');
    assert.equal(harness.getElement('import-warnings').style.display, 'block');
    assert.equal(harness.getElement('import-warning-count').textContent, '2 skipped row(s) need attention:');
    assert.match(harness.getElement('import-warnings-list').innerHTML, /12abc/);
    assert.match(harness.getElement('import-warnings-list').innerHTML, /Name is required/);
    assert.equal(harness.getElement('salary_password').value, '');
    assert.equal(harness.getElement('skip-bad-rows-btn').textContent, 'Skip these rows and import the rest');
});

test('row-error response without skip shows zero imported and disables preview actions', async () => {
    const harness = createHarness({
        fetchResponse: {
            status: 'error',
            imported: 0,
            skipped: 0,
            total_errors: 2,
            errors: [
                'Row 2, salary: "12abc" is not a number.',
                'Row 3, name: Name is required.',
            ],
            row_errors: [
                { row: 2, column: 'salary', message: 'not a number' },
                { row: 3, column: 'name', message: 'Name is required' },
            ],
            errors_note: null,
        },
    });
    harness.getElement('sep-comma').checked = true;
    const csv =
        'Name,Phone,Salary\n' +
        'Valid One,0911234567,"12,000"\n' +
        'Bad Salary,0922345678,"12,abc"\n' +
        ',0933456789,8000\n';

    harness.run(`parseDataFromText(${JSON.stringify(csv)})`);
    await harness.run('importEmployees(false)');

    const body = JSON.parse(harness.fetchCalls[0].init.body);
    assert.equal(body.skip_bad_rows, false);
    assert.equal(harness.getElement('import-row-errors').style.display, 'block');
    assert.equal(harness.getElement('preview-actions').style.display, 'none');
    assert.equal(
        harness.getElement('import-error-summary').textContent,
        '0 imported. Nothing was imported. Fix these rows and try again, or explicitly skip them.'
    );
    assert.equal(harness.getElement('import-error-body').children.length, 2);
});
