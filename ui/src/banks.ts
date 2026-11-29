const BANK_LABEL: Record<string, string> = {
  BankA: "Bank A",
  BankB: "Bank B",
  CoopBank: "Co-op Bank",
  BankC: "Bank C",
  BankD: "Bank D",
};

export const bankLabel = (bank: string) => BANK_LABEL[bank.replace(/MSP$/, "")] ?? bank;
/** Demo analyst identity per bank (the ledger records it as analyst:<id>). */
export const analystFor = (bank: string) => `${bank.toLowerCase()}-analyst-01`;
