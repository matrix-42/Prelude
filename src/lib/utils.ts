/**
 * cn() class-merge helper.
 * Adapted from vercel/ai-chatbot lib/utils.ts (Apache-2.0,
 * https://github.com/vercel/ai-chatbot). Only the cn helper is kept;
 * the rest of the upstream file is chat-app specific.
 */
import { type ClassValue, clsx } from 'clsx';
import { twMerge } from 'tailwind-merge';

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}
