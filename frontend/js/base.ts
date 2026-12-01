import './jquery-importer';
import * as bootstrap from 'bootstrap';
import jQuery from 'jquery';

import select2 from 'select2';
import * as bsUtils from './bsUtils';
import * as rlUtils from './rlUtils';

import 'htmx.org';

import '../css/base.scss';

// Select2's declarations describe the jQuery plugin, not its CommonJS factory.
const installSelect2 = select2 as unknown as (
  root: Window,
  jquery: JQueryStatic,
) => JQueryStatic;
installSelect2(window, jQuery);

document.addEventListener('DOMContentLoaded', () => {
  // document.body is not available until the DOM is loaded.
  document.body.addEventListener('htmx:responseError', (evt) => {
    bsUtils.showToast(
      `HTMX request failed: ${evt.detail.xhr.status}:
      ${evt.detail.xhr.statusText}
      (${evt.detail.xhr.responseURL})`,
    );
  });
});

globalThis.rlUtils = rlUtils;
globalThis.bsUtils = bsUtils;
globalThis.bootstrap = bootstrap;
