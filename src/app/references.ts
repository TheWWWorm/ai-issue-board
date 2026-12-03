import { Component, computed, inject, input } from '@angular/core';
import { Store } from './store';

export function recordLink(url: string, base = ''): string {
  if (/^https?:\/\//i.test(url)) return url;
  if (/^(#|[a-z][\w+.-]*:)/i.test(url)) return '';
  const [path, fragment] = url.split('#');
  const parts = base.split('/').slice(0, -1);
  for (const part of path.split('/')) {
    if (part === '..') parts.pop();
    else if (part && part !== '.') parts.push(part);
  }
  return (
    'file?path=' +
    encodeURIComponent(parts.join('/')) +
    (fragment ? '#' + encodeURIComponent(fragment) : '')
  );
}

@Component({
  selector: 'lab-references',
  template: `@for (part of parts(); track $index) {
    @if (part.href) {
      <a
        [href]="part.href"
        [attr.target]="part.external ? '_blank' : null"
        [attr.rel]="part.external ? 'noopener noreferrer' : null"
        (click)="part.issue && store.followIssue($event, part.issue)">{{
        part.text
      }}</a>
    } @else {
      <span>{{ part.text }}</span>
    }
  }`,
})
export class References {
  readonly store = inject(Store);
  readonly text = input.required<string>();
  readonly projectsOnly = input(false);
  readonly parts = computed(() => {
    const repo = this.projectsOnly() ? '' : this.store.board()?.meta.code_repo;
    return this.text()
      .split(/((?<![\w@])@[a-z0-9]+(?:-[a-z0-9]+)*\b|\b[A-Z][A-Z0-9]*-[\w]+(?:-[\w]+)*\b)/gi)
      .flatMap((text, index) => (index % 2 || !repo ? [text] : text.split(commitId)))
      .filter(Boolean)
      .map((text) => {
        const project =
          text.startsWith('@') &&
          this.store.directory().projects.find((p) => p.slug === text.slice(1).toLowerCase());
        const issue = !this.projectsOnly() && this.store.byId().has(text) ? text : '';
        const commit = repo && new RegExp('^' + commitId.source + '$').test(text);
        return {
          text,
          issue,
          external: !project && !issue && commit,
          href: project
            ? this.store.projectUrl(project.slug)
            : issue
              ? this.store.issueUrl(issue)
              : commit
                ? `https://github.com/${repo}/commit/${text}`
                : '',
        };
      });
  });
}

/** An abbreviated or full Git commit ID: hexadecimal with at least one digit and one letter. */
const commitId = /\b((?=[0-9a-f]*[a-f])(?=[a-f]*[0-9])[0-9a-f]{7,40})\b/;
