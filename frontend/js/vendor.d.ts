declare module '*.css';
declare module '*.scss';
declare module 'jstree';

// These package subpaths do not expose declarations alongside their JS files.
declare module 'datatables.net-bs5/js/dataTables.bootstrap5.js' {
  export { default } from 'datatables.net-bs5';
}

declare module 'datatables.net-fixedcolumns/js/dataTables.fixedColumns.js' {
  export { default } from 'datatables.net-fixedcolumns';
}

declare module 'datatables.net-plugins/i18n/*.mjs' {
  const language: import('datatables.net').Language;
  export default language;
}

// ProseMirror still imports the pre-v15 Markdown-it token declaration path.
declare module 'markdown-it/lib/token.mjs' {
  export { Token as default } from 'markdown-it';
}

declare module 'sparklines' {
  interface Options {
    width: number;
    lineColor: string;
    startColor: string;
    endColor: string;
    minValue: number;
    maxValue: number;
    tooltip: (value: number, index: number) => string;
  }

  const Sparkline: {
    draw(element: HTMLElement, points: number[], options: Options): void;
  };
  export default Sparkline;
}
