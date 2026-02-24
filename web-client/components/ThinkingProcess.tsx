"use client";

import { useState, useEffect } from "react";
import {
  ChevronDown,
  ChevronUp,
  Check,
  Loader2,
  Search,
  BrainCircuit,
} from "lucide-react";

// ✅ Export Type เพื่อให้ไฟล์อื่นเอาไปใช้กำหนด State ได้
export type StepItem = {
  id: string;
  title: string;
  status: "pending" | "running" | "completed";
  detail?: string;
};

type ThinkingProcessProps = {
  steps: StepItem[];
  isFinished: boolean;
};

export default function ThinkingProcess({
  steps,
  isFinished,
}: ThinkingProcessProps) {
  const [isOpen, setIsOpen] = useState(true);

  // ถ้าเสร็จแล้ว ให้พับเก็บอัตโนมัติ (Optional: ถ้าไม่อยากให้พับก็ลบ useEffect นี้ทิ้ง)
  useEffect(() => {
    if (isFinished) {
      setIsOpen(false); // เปิดบรรทัดนี้ถ้าอยากให้มันพับเก็บเองเมื่อเสร็จ
    }
  }, [isFinished]);

  if (steps.length === 0) return null;

  return (
    <div className="w-full max-w-md mb-4 mt-2 animate-in fade-in slide-in-from-top-2 duration-300">
      <div className="border border-slate-200 bg-white rounded-xl overflow-hidden shadow-sm">
        {/* Header */}
        <button
          onClick={() => setIsOpen(!isOpen)}
          className="w-full flex items-center justify-between px-4 py-3 bg-slate-50 hover:bg-slate-100 transition-colors"
        >
          <div className="flex items-center gap-2 text-sm font-medium text-slate-700">
            {isOpen ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
            <span>{steps.length} ขั้นตอน</span>
          </div>
          <div className="flex items-center gap-2">
            {isFinished ? (
              <span className="text-xs font-medium text-green-600 flex items-center gap-1">
                <Check size={12} /> เสร็จสิ้น
              </span>
            ) : (
              <span className="text-xs font-medium text-orange-500 flex items-center gap-1">
                <Loader2 size={12} className="animate-spin" /> กำลังทำงาน
              </span>
            )}
          </div>
        </button>

        {/* Timeline Body */}
        {isOpen && (
          <div className="p-4 bg-white">
            <div className="relative pl-2">
              <div className="absolute left-[15px] top-2 bottom-4 w-0.5 bg-slate-200" />

              {steps.map((step, index) => {
                // Logic: ถ้า isFinished เป็น true ทุกอันต้องเขียว
                const isDone = step.status === "completed" || isFinished;
                const isActive = step.status === "running" && !isFinished;

                return (
                  <div
                    key={step.id}
                    className="relative flex gap-4 mb-4 last:mb-0 group"
                  >
                    <div
                      className={`relative z-10 w-8 h-8 rounded-full flex items-center justify-center border-2 flex-shrink-0 bg-white transition-all duration-300 ${
                        isDone
                          ? "border-green-500 text-green-500"
                          : isActive
                          ? "border-orange-500 text-orange-500"
                          : "border-slate-200 text-slate-300"
                      }`}
                    >
                      {isDone ? (
                        <Check size={14} strokeWidth={3} />
                      ) : isActive ? (
                        <Loader2 size={16} className="animate-spin" />
                      ) : (
                        <Search size={14} />
                      )}
                    </div>

                    <div className="flex-1 pt-1">
                      <p
                        className={`text-sm font-medium ${
                          isActive ? "text-slate-800" : "text-slate-500"
                        }`}
                      >
                        {step.title}
                      </p>
                      {step.detail && (
                        <div className="mt-2 p-3 bg-slate-50 border border-slate-100 rounded-lg text-xs text-slate-600 leading-relaxed animate-in fade-in">
                          <div className="flex items-center gap-1.5 mb-1 font-semibold text-slate-700">
                            <BrainCircuit size={12} /> รายละเอียด
                          </div>
                          {step.detail}
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        )}
      </div>

      {/* --- Footer Status (Pulsing Dot) --- */}
      {!isFinished && (
        <div className="flex items-center gap-3 mt-3 ml-1 animate-pulse">
          <div className="w-2.5 h-2.5 bg-orange-500 rounded-full shadow-[0_0_8px_rgba(249,115,22,0.6)]" />
          <span className="text-xs text-slate-500 font-medium">
            กำลังคิด...
          </span>
        </div>
      )}
    </div>
  );
}
