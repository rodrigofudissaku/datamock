// Events the payments service publishes. Only usable with the AI planner (--types).
export interface PaymentCaptured {
  paymentId: string;        // uuid
  orderId: string;          // orders.id
  amount: number;           // equals the order total
  currency: "USD" | "EUR" | "GBP" | "BRL";
  method: "card" | "pix" | "paypal";
  capturedAt: string;       // ISO 8601, after the order was placed
}
