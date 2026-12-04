-- Cấu hình PalMapSync (PalTool ghi đè file này khi cài; có thể sửa tay rồi khởi động lại game).
return {
    -- Bao lâu kiểm tra một lần (mili giây).
    interval_ms = 2000,
    -- Cả đội cùng nhận EXP khi một người mở điểm dịch chuyển.
    share_exp = true,
    -- Hệ số EXP người khác nhận so với người mở (1.0 = bằng nhau).
    exp_multiplier = 1.0,
    -- Giới hạn EXP chia cho mỗi điểm (chặn trường hợp đo nhầm cả EXP đánh quái cùng lúc).
    max_exp_per_point = 50000,
    -- Người vào sau (hoặc vừa vào lại) được bù các điểm cả đội đã mở (không kèm EXP).
    catch_up = true,
    -- Ghi thêm log chi tiết vào ue4ss/UE4SS.log.
    debug = true,
    -- Ghi nhật ký chẩn đoán vào diag.jsonl (PalTool gửi lên dữ liệu chung để sửa mod).
    diag = true,
}
