import { login } from "./auth";
import { seedUser } from "./users";

export function handleLogin(username: string, password: string): string | null {
  return login(username, password);
}

export function ensureSeed(username: string) {
  return seedUser(username);
}
