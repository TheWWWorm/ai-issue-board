import { Component, inject, input } from '@angular/core';
import { recordLink } from '../references';
import { FormsModule } from '@angular/forms';
import { Detail, Link } from '../models';
import { Store } from '../store';
import { Attachments } from './attachments';

@Component({
  selector: 'lab-task-fields',
  imports: [FormsModule, Attachments],
  templateUrl: './task-fields.html',
  styleUrl: './task-fields.css',
})
export class TaskFields {
  readonly store = inject(Store);
  readonly task = input.required<Detail>();
  url = '';
  caption = '';
  path() {
    return 'items/' + encodeURIComponent(this.task().id);
  }
  update(fields: Record<string, unknown>) {
    return this.store.change('PATCH', this.path(), fields);
  }
  async link() {
    if (
      await this.store.change('POST', this.path() + '/links', {
        url: this.url,
        title: this.caption,
      })
    ) {
      this.url = '';
      this.caption = '';
    }
  }
  upload(files: string[]) {
    void this.store.change('POST', this.path() + '/images', {
      files,
      by: this.store.actor() || 'human',
    });
  }
  href(link: Link) {
    return recordLink(link.url);
  }
}
