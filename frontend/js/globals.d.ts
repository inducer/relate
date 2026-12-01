import type { MathJaxConfiguration } from './base-with-markup';

declare global {
  var rlUtils: typeof import('./rlUtils');
  var bsUtils: typeof import('./bsUtils');
  var rlCodemirror: typeof import('./codemirror');
  var rlProsemirror: typeof import('./prosemirror');
  var rlFullCalendar: typeof import('./fullcalendar');
  var rlDataTables: typeof import('./datatables');

  interface Window {
    $: JQueryStatic;
    jQuery: JQueryStatic;
    MathJax: MathJaxConfiguration;
  }

  interface HTMLElementEventMap {
    'htmx:responseError': CustomEvent<{ xhr: XMLHttpRequest }>;
  }
}
