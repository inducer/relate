import * as bootstrap from 'bootstrap';

function toastElement(id: string): HTMLElement {
  const element = document.getElementById(id);
  if (!element) {
    throw new Error(`Toast element is missing: ${id}`);
  }
  return element;
}

export function showToast(
  msg: string,
  title?: string,
  {
    autohide = true,
    spinner = false,
  }: { autohide?: boolean; spinner?: boolean } = {},
) {
  const errorToast = toastElement('relate-ui-toast');
  toastElement('relate-ui-toast-body').innerHTML = msg;
  if (title) {
    toastElement('relate-ui-toast-title').innerHTML = title;
  }
  if (spinner) {
    const indicator = document.createElement('span');
    indicator.className = 'spinner-border spinner-border-sm me-2';
    indicator.setAttribute('aria-hidden', 'true');
    toastElement('relate-ui-toast-body').prepend(indicator);
  }
  const existingToast = bootstrap.Toast.getInstance(errorToast);
  if (existingToast) {
    existingToast.dispose();
  }
  const toast = new bootstrap.Toast(errorToast, { autohide, animation: false });
  toast.show();
}

export function hideToast() {
  const toast = bootstrap.Toast.getInstance(toastElement('relate-ui-toast'));
  if (toast) {
    toast.hide();
  }
}
