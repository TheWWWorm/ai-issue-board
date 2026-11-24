import { Component, inject, input } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { Detail, Link } from '../models';
import { Store } from '../store';
import { Attachments } from './attachments';

@Component({
  selector: 'lab-task-fields',
  imports: [FormsModule, Attachments],
  templateUrl: './task-fields.html',
  styles: [
    'details{margin:12px 0}summary{cursor:pointer;font-weight:650}details>div,details>form{margin-top:8px}.files{margin:10px 0}.links{display:grid;gap:5px}',
  ],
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
    if (/^https?:\/\//i.test(link.url)) return link.url;
    const [path, hash] = link.url.split('#');
    return '/file?path=' + encodeURIComponent(path) + (hash ? '#' + encodeURIComponent(hash) : '');
  }
}
