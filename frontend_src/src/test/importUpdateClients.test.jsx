// Updating existing clients from a spreadsheet: the wizard offers the mode,
// asks the server in that mode, shows every change old → new, and only then
// applies it.
import { describe, test, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';

const UPDATE_FIELDS = [{ key: 'id', label: 'ID' }, { key: 'name', label: 'Name' },
                       { key: 'address', label: 'Address' }];
const CREATE_FIELDS = [{ key: 'name', label: 'Name', required: true }, { key: 'address', label: 'Address' }];
const PREVIEW = {
  mode: 'update', total: 2, update: 1, unchanged: 0, not_found: 1, error: 0,
  rows: [
    { index: 0, status: 'update', client_id: 7, client_name: 'Aya', matched_by: 'id',
      changes: [{ field: 'address', label: 'Address', old: null, new: 'Hamra, Beirut' }] },
    { index: 1, status: 'not_found', note: 'No client with ID 99' },
  ],
};

const api = vi.hoisted(() => ({
  getImportSchema: vi.fn(),
  validateImport: vi.fn(),
  commitImport: vi.fn(),
}));
vi.mock('../api/client', () => api);
vi.mock('xlsx', () => ({
  read: () => ({ SheetNames: ['S'], Sheets: { S: {} } }),
  utils: { sheet_to_json: () => [['ID', 'Name', 'Address'], ['7', 'Aya', 'Hamra, Beirut'], ['99', 'Nobody', 'X']] },
}));
vi.mock('../components/shared', () => ({
  Modal: ({ children }) => <div>{children}</div>,
  toast: vi.fn(),
}));
vi.mock('../components/SearchSelect.jsx', () => ({ default: () => <span /> }));
vi.mock('../hooks/useLocale.jsx', () => ({
  useLocale: () => ({ t: (k, o) => (o ? `${k} ${JSON.stringify(o)}` : k) }),
}));

import ImportWizard from '../components/ImportWizard';

beforeEach(() => {
  vi.clearAllMocks();
  api.getImportSchema.mockImplementation((_e, mode) =>
    Promise.resolve({ fields: mode === 'update' ? UPDATE_FIELDS : CREATE_FIELDS }));
  api.validateImport.mockResolvedValue(PREVIEW);
  api.commitImport.mockResolvedValue({ mode: 'update', updated: 1, unchanged: 0, not_found: 1, failed: 0, rows: [] });
});

async function flush() { await act(async () => { await new Promise(r => setTimeout(r, 0)); }); }

describe('updating existing clients from a file', () => {
  test('is offered only where the caller allows it', async () => {
    render(<ImportWizard entity="suppliers" onClose={() => {}} />);
    await flush();
    expect(screen.queryByText('imports.mode_update')).toBeNull();
  });

  test('shows each change before applying it, and applies it in update mode', async () => {
    const onDone = vi.fn();
    const { container } = render(<ImportWizard entity="clients" canUpdate onClose={() => {}} onDone={onDone} />);
    await flush();
    expect(api.getImportSchema).toHaveBeenLastCalledWith('clients', 'create');

    await act(async () => { fireEvent.click(screen.getByLabelText(/imports.mode_update/)); });
    await flush();
    expect(api.getImportSchema).toHaveBeenLastCalledWith('clients', 'update');
    expect(screen.getByText('imports.updateHow')).toBeTruthy();

    const file = new File(['x'], 'clients.xlsx');
    file.arrayBuffer = async () => new ArrayBuffer(1);
    await act(async () => { fireEvent.change(container.querySelector('input[type=file]'), { target: { files: [file] } }); });
    await flush();
    // ID, Name and Address are matched to the sheet's headers automatically.
    await act(async () => { fireEvent.click(screen.getByText('imports.next')); });
    await flush();
    expect(api.validateImport).toHaveBeenCalledWith('clients', expect.objectContaining({
      mode: 'update',
      rows: [{ id: '7', name: 'Aya', address: 'Hamra, Beirut' }, { id: '99', name: 'Nobody', address: 'X' }],
    }));
    expect(container.textContent).toContain('Aya');
    expect(container.querySelector('.import-change').textContent).toBe('Address: — → Hamra, Beirut');
    expect(container.textContent).toContain('No client with ID 99');

    await act(async () => { fireEvent.click(screen.getByText('imports.runUpdate {"count":1}')); });
    await flush();
    expect(api.commitImport).toHaveBeenCalledWith('clients', expect.objectContaining({ mode: 'update' }));
    expect(onDone).toHaveBeenCalled();
    expect(container.textContent).toContain('imports.updateSummary');
  });
});
