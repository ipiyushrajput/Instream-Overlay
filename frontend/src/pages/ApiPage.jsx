import React from "react";
import ApiExplorer from "../ApiExplorer.jsx";
import { PageBody, PageHeader } from "../components/layout/PageHeader";

export default function ApiPage() {
  return (
    <div>
      <PageHeader title="API explorer" />
      <PageBody>
        <ApiExplorer mode="common" />
      </PageBody>
    </div>
  );
}
