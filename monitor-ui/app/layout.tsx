import type { Metadata } from 'next';
import './globals.css';

export const metadata: Metadata = {
  title: 'Claire monitor — Ming Hwee',
  description: 'Operations dashboard for the Ming Hwee WhatsApp assistant.',
  icons: {
    icon: [
      { url: '/favicon.ico', sizes: '16x16 32x32' },
      { url: '/brand/favicon-32x32.png', sizes: '32x32', type: 'image/png' },
      { url: '/brand/icon-192.png', sizes: '192x192', type: 'image/png' },
    ],
    apple: { url: '/brand/apple-touch-icon.png', sizes: '180x180' },
  },
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className="h-full">
      <body className="min-h-full text-slate-800 antialiased">{children}</body>
    </html>
  );
}
