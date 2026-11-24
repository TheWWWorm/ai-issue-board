import { Component, inject, input, output, signal } from '@angular/core';
import { Store } from '../store';

@Component({
  selector: 'lab-attachments',
  templateUrl: './attachments.html',
  styles: [
    ':host{display:block}.drop{display:grid;gap:6px;padding:10px;border:1px dashed #9eae99;border-radius:7px;font-size:12px}.drop input{width:100%;padding:4px}.thumbs{display:flex;gap:6px;flex-wrap:wrap}.thumbs img{width:70px;height:48px;object-fit:contain}',
  ],
})
export class Attachments {
  readonly store = inject(Store);
  readonly files = input<string[]>([]);
  readonly uploaded = output<string[]>();
  readonly uploading = signal(false);
  async send(files: File[]) {
    if (!files.length || this.uploading()) return;
    this.uploading.set(true);
    try {
      const names: string[] = [];
      for (const file of files) {
        if (file.size > 15000000) throw Error('Each picture must be 15 MB or smaller.');
        const data = await new Promise<string>((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result));
          reader.onerror = () => reject(Error('Cannot read picture'));
          reader.readAsDataURL(file);
        });
        names.push((await this.store.request<{ file: string }>('POST', 'images', { data })).file);
      }
      this.uploaded.emit(names);
    } catch (error) {
      this.store.report(error);
    } finally {
      this.uploading.set(false);
    }
  }
  pick(input: HTMLInputElement) {
    void this.send(Array.from(input.files ?? []));
    input.value = '';
  }
  drop(e: DragEvent) {
    e.preventDefault();
    void this.send(Array.from(e.dataTransfer?.files ?? []));
  }
  paste(e: ClipboardEvent) {
    const files = Array.from(e.clipboardData?.files ?? []);
    if (files.length) {
      e.preventDefault();
      void this.send(files);
    }
  }
}
