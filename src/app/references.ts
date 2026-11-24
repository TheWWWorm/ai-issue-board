import { Component, computed, inject, input } from '@angular/core';
import { Store } from './store';

@Component({
  selector: 'lab-references',
  template: `@for (part of parts(); track $index) {
    @if (part.href) {
      <a [href]="part.href" (click)="part.issue && store.followIssue($event, part.issue)">{{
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
  readonly parts = computed(() =>
    this.text()
      .split(/((?<![\w@])@[a-z0-9]+(?:-[a-z0-9]+)*\b|\b[A-Z][A-Z0-9]*-[\w]+(?:-[\w]+)*\b)/gi)
      .filter(Boolean)
      .map((text) => {
        const project =
          text.startsWith('@') &&
          this.store.directory().projects.find((p) => p.slug === text.slice(1).toLowerCase());
        const issue = !this.projectsOnly() && this.store.byId().has(text) ? text : '';
        return {
          text,
          issue,
          href: project
            ? this.store.projectUrl(project.slug)
            : issue
              ? this.store.issueUrl(issue)
              : '',
        };
      }),
  );
}
