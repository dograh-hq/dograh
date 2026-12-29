# Dograh Community tiếng Việt

Dograh giúp bạn tạo trợ lý giọng nói, thiết kế kịch bản hội thoại, gọi thử qua trình duyệt và quản lý chiến dịch gọi điện. Bản này đặt tiếng Việt làm mặc định cho giao diện web.

## Dùng lần đầu

1. Mở trang đăng nhập. Nếu máy chủ cho phép đăng ký, chọn **Đăng ký** và nhập email cùng mật khẩu.
2. Trong **Nhà cung cấp**, kết nối dịch vụ nhận dạng giọng nói, mô hình ngôn ngữ và dịch vụ tổng hợp giọng nói.
3. Mở **Trợ lý giọng nói**, chọn **Tạo trợ lý** rồi thiết lập lời chào, mục tiêu và điều kiện kết thúc.
4. Chọn tiếng Việt cho mô hình nhận dạng và một giọng đọc hỗ trợ tiếng Việt. Ngôn ngữ giao diện không thay đổi các cài đặt này.
5. Lưu bản nháp và gọi thử bằng trình duyệt. Kiểm tra quyền micrô, bản chép lời và kết quả trong **Lượt chạy trợ lý** trước khi xuất bản.
6. Khi đã có kết nối tổng đài, hãy thử với một số được phép liên hệ trước khi tạo chiến dịch. Kiểm tra yêu cầu ngừng liên hệ và quyền ghi âm.

## Ví dụ lời chào

“Xin chào, tôi là trợ lý AI của Thiên Lộc Travel. Tôi gọi theo yêu cầu tư vấn chuyến bay của anh chị. Bây giờ anh chị có tiện trao đổi không?”

Nếu khách từ chối, hãy kết thúc lịch sự. Chỉ báo giá khi có dữ liệu từ nguồn được cấp phép. Không yêu cầu mật khẩu, mã PIN hoặc OTP.

## Chọn ngôn ngữ khi biên dịch

Chạy trong thư mục ui với Node.js 24 và các phụ thuộc từ tệp khóa.

```bash
npm ci
NEXT_PUBLIC_UI_LANGUAGE=vi npm run build
```

Dùng giá trị en để tạo giao diện tiếng Anh. Cần biên dịch lại khi đổi ngôn ngữ. Image dựng sẵn từ Docker Hub không chứa bản dịch trong nhánh này. Nếu dùng Docker, hãy dựng lại UI từ mã nguồn đã sửa.

## Bổ sung bản dịch

- Thêm cặp câu gốc và bản dịch vào [từ điển](ui/src/lib/vi.json). Gọi hàm uiText từ [mô-đun ngôn ngữ](ui/src/lib/uiText.ts) tại nơi hiển thị.
- Giữ nguyên tên trường API, mã trạng thái, biến mẫu, giá trị biểu mẫu và nội dung người dùng. Chuỗi chưa có bản dịch được giữ nguyên.
- Kiểm tra bố cục trên màn hình nhỏ, nhãn dành cho trình đọc màn hình và thông báo lỗi.
- Chạy npm test trong thư mục ui. Bộ kiểm thử hiện hữu dùng nhãn tiếng Anh. Các kiểm thử trong uiText.test.ts kiểm tra cả ngôn ngữ mặc định và chế độ tiếng Anh.

Xem thêm [hướng dẫn dự án gốc](README.md) và [hướng dẫn thiết lập môi trường](docs/contribution/setup.mdx).
