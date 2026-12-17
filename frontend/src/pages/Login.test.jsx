import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import Login from './Login';

const mockLoadPhone = jest.fn();
jest.mock('@/components/auth/PhoneAuthSection', () => {
  mockLoadPhone();
  return { __esModule: true, default: () => <input aria-label="Phone number" /> };
});
jest.mock('@/services/firebase.service', () => ({}));
jest.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: null }) }));
jest.mock('axios', () => ({ post: jest.fn() }));
jest.mock('react-router-dom', () => ({
  useNavigate: () => jest.fn(),
  Link: ({ children }) => <a href="/">{children}</a>,
}), { virtual: true });

test('email login defers the phone form until it is selected', async () => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement('div');
  document.body.appendChild(container);
  const root = createRoot(container);
  const query = name => container.querySelector(`[data-testid="${name}"]`);
  try {
    await act(async () => { root.render(<Login />); });
    expect(query('login-email-input')).not.toBeNull();
    expect(mockLoadPhone).not.toHaveBeenCalled();
    await act(async () => { query('login-method-phone').click(); });
    expect(mockLoadPhone).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[aria-label="Phone number"]')).not.toBeNull();
    await act(async () => { query('login-method-email').click(); });
    expect(query('login-email-input')).not.toBeNull();
    expect(container.querySelector('[aria-label="Phone number"]')).toBeNull();
  } finally {
    await act(async () => { root.unmount(); });
    container.remove();
    delete globalThis.IS_REACT_ACT_ENVIRONMENT;
  }
});
