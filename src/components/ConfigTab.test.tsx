import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, cleanup, act } from '@testing-library/react';

const t = (key: string) => key; // react-i18next keeps t stable across renders
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t }) }));

// A plain function, set per test: vi.fn's own bookkeeping reports a rejected promise as unhandled.
const api: Record<string, () => Promise<unknown>> = {
  getCatalog: async () => [],
  getSubscriptions: async () => [],
  getEnabledModuleIds: async () => [],
};
vi.mock('../services/api', () => ({ useModuleApi: () => api }));

import ConfigTab from './ConfigTab';

const open = async () => {
  render(<ConfigTab />);
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
};

describe('ConfigTab notifications note', () => {
  afterEach(() => cleanup());

  it('links to Notifications when the module is enabled', async () => {
    api.getEnabledModuleIds = async () => ['risk', 'notifications'];
    await open();
    expect(screen.getByRole('link', { name: /config.go_to_notifications/ }).getAttribute('href')).toBe('/notifications');
    expect(screen.queryByText('config.notifications_inactive')).toBeNull();
  });

  it('says the module must be enabled, with no link, when it is not', async () => {
    api.getEnabledModuleIds = async () => ['risk'];
    await open();
    expect(screen.getByText('config.notifications_inactive')).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
  });

  it('shows no link and no claim when the module list cannot be read', async () => {
    api.getEnabledModuleIds = () => Promise.reject(new Error('offline'));
    await open();
    expect(screen.getByText('config.notifications_moved')).toBeTruthy();
    expect(screen.queryByRole('link')).toBeNull();
    expect(screen.queryByText('config.notifications_inactive')).toBeNull();
  });
});
