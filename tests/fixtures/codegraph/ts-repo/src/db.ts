export class Db {
  private rows: string[] = [];

  query(sql: string): string[] {
    return this.rows;
  }

  insert(row: string): void {
    this.rows.push(row);
  }
}

export function connectDb(): Db {
  return new Db();
}
