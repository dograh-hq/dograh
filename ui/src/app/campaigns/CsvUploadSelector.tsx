'use client';

import { useRef, useState } from 'react';
import { toast } from 'sonner';

import { getPresignedUploadUrlApiV1S3PresignedUploadUrlPost } from '@/client/sdk.gen';
import { Button } from '@/components/ui/button';
import { Label } from '@/components/ui/label';
import { MAX_UPLOAD_BYTES, uploadLimitLabel, uploadToStorage } from '@/lib/directUpload';
import logger from '@/lib/logger';
import { uiText } from "@/lib/uiText";

interface CsvUploadSelectorProps {
  onFileUploaded: (fileKey: string, fileName: string) => void;
  selectedFileName?: string;
}

export default function CsvUploadSelector({ onFileUploaded, selectedFileName }: CsvUploadSelectorProps) {
  const [uploading, setUploading] = useState(false);
  const [uploadProgress, setUploadProgress] = useState(0);
  const fileInputRef = useRef<HTMLInputElement>(null);

  const handleFileSelect = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    if (!file) return;

    // Validate file type
    if (!file.name.endsWith('.csv')) {
      toast.error(uiText("Please select a CSV file"));
      return;
    }

    // Validate file size
    if (file.size > MAX_UPLOAD_BYTES.campaignCsv) {
      toast.error(`Maximum file size is ${uploadLimitLabel('campaignCsv')}`);
      return;
    }

    setUploading(true);
    setUploadProgress(0);

    try {
      // Step 1: Request signed upload form
      logger.info('Requesting upload form for:', file.name);
      const { data: presignedData, error } = await getPresignedUploadUrlApiV1S3PresignedUploadUrlPost({
        body: {
          file_name: file.name,
          file_size: file.size,
          content_type: 'text/csv',
        },
      });

      if (error || !presignedData) {
        throw new Error(uiText("Failed to get upload URL"));
      }

      logger.info('Received upload form, uploading file...');

      // Step 2: Upload file directly to S3/MinIO
      await uploadToStorage(presignedData, file);

      setUploadProgress(100);
      logger.info('File uploaded successfully, file_key:', presignedData.file_key);

      // Step 3: Notify parent with file_key
      onFileUploaded(presignedData.file_key, file.name);
      toast.success(`File uploaded: ${file.name}`);
    } catch (error) {
      logger.error('Error uploading CSV:', error);
      toast.error(error instanceof Error ? error.message : uiText("Failed to upload CSV file"));
    } finally {
      setUploading(false);
      setUploadProgress(0);
      // Reset file input
      if (fileInputRef.current) {
        fileInputRef.current.value = '';
      }
    }
  };

  const handleButtonClick = () => {
    fileInputRef.current?.click();
  };

  return (
    <div className="space-y-2">
      <Label>{uiText("CSV File")}</Label>
      <div className="flex items-center gap-4">
        <input
          ref={fileInputRef}
          type="file"
          accept=".csv"
          onChange={handleFileSelect}
          className="hidden"
        />
        <Button
          type="button"
          variant="outline"
          onClick={handleButtonClick}
          disabled={uploading}
        >
          {uploading ? `Uploading... ${uploadProgress}%` : uiText("Upload CSV File")}
        </Button>
        {selectedFileName && !uploading && (
          <div className="flex-1 text-sm">
            <span className="text-muted-foreground">{uiText("Selected:")} </span>
            <span className="text-primary">{selectedFileName}</span>
          </div>
        )}
      </div>
      <p className="text-sm text-muted-foreground">
        Upload a CSV file with contact data. Must include phone_number column.
        The columns can be accessed as initial_context in the workflow nodes. <br/>
        {uiText("Max")} {uploadLimitLabel('campaignCsv')}.
      </p>
    </div>
  );
}
