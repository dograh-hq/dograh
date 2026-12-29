"use client";

import { Zap } from 'lucide-react';

import { PageLayout } from '@/components/layout/PageLayout';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { uiText } from "@/lib/uiText";

export default function AutomationPage() {
    return (
        <PageLayout title={uiText("Automation")} description={uiText("Automate your workflows and processes")}>

            <Card>
                <CardHeader>
                    <CardTitle>{uiText("Coming Soon")}</CardTitle>
                    <CardDescription>
                        {uiText("Automation features are currently under development")}
                    </CardDescription>
                </CardHeader>
                <CardContent>
                    <div className="text-center py-12">
                        <Zap className="w-16 h-16 mx-auto mb-6" />
                        <p className="text-lg mb-4">
                            {uiText("We're working on powerful automation features to help you streamline your workflows.")}
                        </p>
                        <p>
                            {uiText("Automate repetitive tasks, trigger actions based on events, and create intelligent workflow pipelines.")}
                        </p>
                        <p className="mt-4">
                            {uiText("Check back soon for updates!")}
                        </p>
                    </div>
                </CardContent>
            </Card>
        </PageLayout>
    );
}
