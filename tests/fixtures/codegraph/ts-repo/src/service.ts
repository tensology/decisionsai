import { handleLogin } from "./api";
import { connectDb, Db } from "./db";

export class AuthService {
  db: Db = connectDb();

  authenticate(username: string, password: string): string | null {
    const token = handleLogin(username, password);
    if (token) this.db.insert(token);
    return token;
  }
}

export function runLoginFlow(username: string, password: string): string | null {
  const service = new AuthService();
  return service.authenticate(username, password);
}
